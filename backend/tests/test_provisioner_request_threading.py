"""Regression tests for provisioner request-path K8s IO threading and Pod specs."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import requests
import urllib3
from blockbuster import BlockBuster
from kubernetes.client.rest import ApiException
from support.shell import find_script_bash


@pytest.mark.parametrize(
    ("phase", "container", "reason", "alive"),
    [
        ("Running", "sandbox", "CrashLoopBackOff", False),
        ("Running", "sandbox", "ContainerCreating", True),
        ("Running", "sidecar", "CrashLoopBackOff", True),
        ("Unknown", "sandbox", "CrashLoopBackOff", None),
    ],
)
def test_provisioner_reports_crash_loop_for_named_sandbox_container(monkeypatch, provisioner_module, phase, container, reason, alive):
    from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend

    core = MagicMock()
    status = SimpleNamespace(name=container, state=SimpleNamespace(waiting=SimpleNamespace(reason=reason)))
    core.read_namespaced_pod.return_value = SimpleNamespace(
        metadata=SimpleNamespace(uid="pod-generation"),
        status=SimpleNamespace(phase=phase, container_statuses=[status]),
    )
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.read_namespaced_service.return_value = _node_port_service("test")
    core.read_namespaced_service.return_value.metadata.annotations = {"deer-flow/pod-uid": "pod-generation"}
    provisioner_result = provisioner_module.get_sandbox("test")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: SimpleNamespace(status_code=200, ok=True, json=provisioner_result.model_dump))

    assert RemoteSandboxBackend("http://provisioner.test")._provisioner_is_alive("test") is alive


def test_presence_checks_pod_without_requiring_service_or_access_url(monkeypatch, provisioner_module):
    core = MagicMock()
    core.read_namespaced_pod.return_value = SimpleNamespace(metadata=SimpleNamespace(uid="pod-generation"), status=SimpleNamespace(phase="Pending"))
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    assert provisioner_module.sandbox_presence("sandbox-id").model_dump() == {"sandbox_id": "sandbox-id", "exists": True, "container_id": "pod-generation"}
    core.read_namespaced_service.assert_not_called()
    core.read_namespaced_pod.assert_called_once_with("sandbox-sandbox-id", provisioner_module.K8S_NAMESPACE)


@pytest.mark.parametrize("service_owner", ["expected-pod", "another-pod", None])
def test_recovery_delete_pins_pod_and_matching_service(monkeypatch, provisioner_module, service_owner):
    core = MagicMock()
    core.read_namespaced_pod.return_value.metadata.uid = "expected-pod"
    core.read_namespaced_service.return_value.metadata = SimpleNamespace(
        uid="service-uid",
        resource_version="12",
        annotations={"deer-flow/pod-uid": service_owner},
    )
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    assert provisioner_module.destroy_sandbox_generation("sandbox-id", "expected-pod")["ok"]
    assert core.delete_namespaced_pod.call_args.kwargs["body"].preconditions.uid == "expected-pod"
    if service_owner == "expected-pod":
        preconditions = core.delete_namespaced_service.call_args.kwargs["body"].preconditions
        assert (preconditions.uid, preconditions.resource_version) == ("service-uid", "12")
    else:
        core.delete_namespaced_service.assert_not_called()


def test_recovery_delete_defers_on_a_changed_pod(monkeypatch, provisioner_module):
    core = MagicMock()
    core.read_namespaced_pod.return_value.metadata.uid = "another-pod"
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.destroy_sandbox_generation("sandbox-id", "expected-pod")
    assert error.value.status_code == 409
    core.delete_namespaced_pod.assert_not_called()
    core.delete_namespaced_service.assert_not_called()


@pytest.mark.parametrize("status", [404, 403, 503])
def test_presence_only_attests_absence_on_kubernetes_not_found(monkeypatch, provisioner_module, status):
    core = MagicMock()
    core.read_namespaced_pod.side_effect = ApiException(status=status)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    if status == 404:
        assert provisioner_module.sandbox_presence("sandbox-id").model_dump() == {"sandbox_id": "sandbox-id", "exists": False, "container_id": None}
    else:
        with pytest.raises(provisioner_module.HTTPException) as error:
            provisioner_module.sandbox_presence("sandbox-id")
        assert error.value.status_code == 500


def test_provisioner_thread_id_pattern_matches_gateway_contract(provisioner_module) -> None:
    from deerflow.utils.thread_id import THREAD_ID_PATTERN

    assert provisioner_module.SAFE_THREAD_ID_PATTERN == THREAD_ID_PATTERN


@pytest.mark.parametrize("thread_id", ["", "thread.with.dot", "../escape", "x" * 65])
def test_provisioner_rejects_noncanonical_thread_ids(provisioner_module, thread_id: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        provisioner_module.CreateSandboxRequest(
            sandbox_id="sandbox-validation",
            thread_id=thread_id,
        )


@pytest.mark.parametrize("thread_id", ["a", "A1_b-2", "x" * 64])
def test_provisioner_accepts_canonical_thread_ids(provisioner_module, thread_id: str) -> None:
    request = provisioner_module.CreateSandboxRequest(
        sandbox_id="sandbox-validation",
        thread_id=thread_id,
    )

    assert request.thread_id == thread_id


def test_provisioner_request_defaults_skills_container_path(provisioner_module) -> None:
    request = provisioner_module.CreateSandboxRequest(
        sandbox_id="sandbox-validation",
    )

    assert request.skills_container_path == "/mnt/skills"
    assert request.max_shell_sessions is None


def test_provisioner_threads_shell_capacity_into_sandbox_pod(
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    fake_core_v1 = _RecordingCoreV1(
        event_loop_thread_id=-1,
        ready_after_service_reads={"sandbox-capacity": 1},
    )
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)

    response = provisioner_module.create_sandbox(
        provisioner_module.CreateSandboxRequest(
            sandbox_id="sandbox-capacity",
            thread_id="thread-1",
            max_shell_sessions=13,
        )
    )

    assert response.status == "Running"
    pod = fake_core_v1.created_pod_specs["sandbox-capacity"]
    env = {item.name: item.value for item in (pod.spec.containers[0].env or [])}
    assert env["MAX_SHELL_SESSIONS"] == "13"


def test_sandbox_pod_default_resources(provisioner_module):
    resources = provisioner_module._build_pod("sandbox-1", "thread-1").spec.containers[0].resources
    assert resources.requests == {"cpu": "100m", "memory": "256Mi", "ephemeral-storage": "500Mi"}
    assert resources.limits == {"cpu": "1000m", "memory": "1Gi", "ephemeral-storage": "500Mi"}


def test_sandbox_pod_resource_overrides(monkeypatch, request):
    monkeypatch.setenv("SANDBOX_CPU_REQUEST", "500m")
    monkeypatch.setenv("SANDBOX_CPU_LIMIT", ".5")
    monkeypatch.setenv("SANDBOX_MEMORY_REQUEST", "1024Mi")
    monkeypatch.setenv("SANDBOX_EPHEMERAL_STORAGE_REQUEST", "1e9")
    monkeypatch.setenv("SANDBOX_EPHEMERAL_STORAGE_LIMIT", "1Gi")
    module = request.getfixturevalue("provisioner_module")
    resources = module._build_pod("sandbox-1", "thread-1").spec.containers[0].resources
    assert resources.requests == {"cpu": "500m", "memory": "1024Mi", "ephemeral-storage": "1e9"}
    assert resources.limits == {"cpu": ".5", "memory": "1Gi", "ephemeral-storage": "1Gi"}


def test_sandbox_pod_disables_default_service_account_token_and_service_links(provisioner_module):
    """Sandbox code must not receive cluster identity or Service-link environment variables."""
    spec = provisioner_module.k8s_client.ApiClient().sanitize_for_serialization(provisioner_module._build_pod("sandbox-1", "thread-1"))["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["enableServiceLinks"] is False


def test_sandbox_container_drops_capabilities_and_blocks_privilege_escalation(provisioner_module):
    """Sandbox code is untrusted; match the local Docker hardening defaults."""
    spec = provisioner_module.k8s_client.ApiClient().sanitize_for_serialization(provisioner_module._build_pod("sandbox-1", "thread-1"))["spec"]
    sandbox = next(container for container in spec["containers"] if container["name"] == "sandbox")
    security_context = sandbox["securityContext"]
    assert security_context["privileged"] is False
    assert security_context["allowPrivilegeEscalation"] is False
    capabilities = security_context["capabilities"]
    assert capabilities["drop"] == ["ALL"]
    assert set(capabilities["add"]) == {"CHOWN", "FOWNER", "SETUID", "SETGID", "DAC_OVERRIDE"}


def test_sandbox_capability_allowlist_matches_local_docker_backend(provisioner_module):
    """The provisioner and local Docker allowlists must not drift apart.

    The docs promise both backends add the same compatibility capabilities, but
    each list is maintained in its own file, so a one-sided change would pass
    every other test.
    """
    local_backend = Path(__file__).resolve().parents[1] / "packages/harness/deerflow/community/aio_sandbox/local_backend.py"
    docker_caps = set(re.findall(r"--cap-add=([A-Z0-9_]+)", local_backend.read_text(encoding="utf-8")))
    spec = provisioner_module.k8s_client.ApiClient().sanitize_for_serialization(provisioner_module._build_pod("sandbox-1", "thread-1"))["spec"]
    sandbox = next(container for container in spec["containers"] if container["name"] == "sandbox")
    pod_caps = set(sandbox["securityContext"]["capabilities"]["add"])

    assert docker_caps, "no --cap-add flags found in local_backend.py; update this guard's extraction"
    assert pod_caps == docker_caps, f"provisioner allowlist {sorted(pod_caps)} drifted from local Docker allowlist {sorted(docker_caps)}"


@pytest.mark.parametrize(
    ("delay", "period", "expected_delay", "expected_period"),
    [(None, None, 5, 5), ("0", None, 0, 5), (None, "2", 5, 2), ("1", "1", 1, 1)],
)
def test_sandbox_readiness_timing(monkeypatch, request, delay, period, expected_delay, expected_period):
    for key, value in (("SANDBOX_READINESS_INITIAL_DELAY_SECONDS", delay), ("SANDBOX_READINESS_PERIOD_SECONDS", period)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("SANDBOX_CONTAINER_PORT", "9090")
    module = request.getfixturevalue("provisioner_module")
    spec = module.k8s_client.ApiClient().sanitize_for_serialization(module._build_pod("sandbox-1", "thread-1"))["spec"]
    sandbox = next(container for container in spec["containers"] if container["name"] == "sandbox")
    probe = {"httpGet": {"path": "/v1/sandbox", "port": 9090}, "timeoutSeconds": 3, "failureThreshold": 3}
    assert sandbox["readinessProbe"] == {**probe, "initialDelaySeconds": expected_delay, "periodSeconds": expected_period}
    assert sandbox["livenessProbe"] == {**probe, "initialDelaySeconds": 10, "periodSeconds": 10}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SANDBOX_READINESS_INITIAL_DELAY_SECONDS", "-1"),
        ("SANDBOX_READINESS_INITIAL_DELAY_SECONDS", ""),
        ("SANDBOX_READINESS_PERIOD_SECONDS", "0"),
        ("SANDBOX_READINESS_PERIOD_SECONDS", "1.5"),
        ("SANDBOX_READINESS_PERIOD_SECONDS", "2147483648"),
    ],
)
def test_invalid_sandbox_readiness_rejected_at_startup(monkeypatch, request, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name):
        request.getfixturevalue("provisioner_module")


@pytest.mark.parametrize("port", ["1", "80", "1023"])
def test_low_sandbox_container_port_propagates_and_lowers_the_port_floor(monkeypatch, request, port):
    """A low port reaches every consumer, and the Pod can bind it without NET_BIND_SERVICE."""
    monkeypatch.setenv("SANDBOX_CONTAINER_PORT", port)
    sandbox_port = int(port)
    module = request.getfixturevalue("provisioner_module")
    assert module.SANDBOX_CONTAINER_PORT == sandbox_port

    spec = module.k8s_client.ApiClient().sanitize_for_serialization(module._build_pod("sandbox-1", "thread-1"))["spec"]
    assert spec["securityContext"]["sysctls"] == [{"name": "net.ipv4.ip_unprivileged_port_start", "value": "0"}]
    sandbox = next(container for container in spec["containers"] if container["name"] == "sandbox")
    assert sandbox["ports"] == [{"name": "http", "containerPort": sandbox_port, "protocol": "TCP"}]
    assert sandbox["readinessProbe"]["httpGet"]["port"] == sandbox_port
    assert sandbox["livenessProbe"]["httpGet"]["port"] == sandbox_port
    assert "NET_BIND_SERVICE" not in sandbox["securityContext"]["capabilities"]["add"]

    service_port = module.k8s_client.ApiClient().sanitize_for_serialization(module._build_service("sandbox-1"))["spec"]["ports"][0]
    assert service_port["port"] == sandbox_port
    assert service_port["targetPort"] == sandbox_port


@pytest.mark.parametrize("port", ["1024", "8080", "65535"])
def test_unprivileged_sandbox_container_port_needs_no_sysctl(monkeypatch, request, port):
    """A port at or above 1024 binds without the capability or a sysctl override."""
    monkeypatch.setenv("SANDBOX_CONTAINER_PORT", port)
    module = request.getfixturevalue("provisioner_module")
    spec = module.k8s_client.ApiClient().sanitize_for_serialization(module._build_pod("sandbox-1", "thread-1"))["spec"]
    assert "sysctls" not in spec.get("securityContext", {})


@pytest.mark.parametrize("port", ["0", "65536", "not-a-port"])
def test_out_of_range_sandbox_container_port_fails_at_startup(monkeypatch, request, port):
    """Outside 1..65535 or non-integer input fails at startup."""
    monkeypatch.setenv("SANDBOX_CONTAINER_PORT", port)
    with pytest.raises(RuntimeError, match="SANDBOX_CONTAINER_PORT"):
        request.getfixturevalue("provisioner_module")


@pytest.mark.parametrize(
    "variable,value",
    [
        ("SANDBOX_CPU_REQUEST", "1001m"),
        ("SANDBOX_MEMORY_LIMIT", "250M"),
        ("SANDBOX_EPHEMERAL_STORAGE_REQUEST", "501Mi"),
        ("SANDBOX_CPU_LIMIT", "NaN"),
        ("SANDBOX_MEMORY_LIMIT", "1e3Mi"),
        ("SANDBOX_MEMORY_REQUEST", "-1"),
        ("SANDBOX_EPHEMERAL_STORAGE_LIMIT", ""),
    ],
)
def test_invalid_sandbox_resources_fail_at_startup(monkeypatch, request, variable, value):
    monkeypatch.setenv(variable, value)
    with pytest.raises(RuntimeError, match=variable):
        request.getfixturevalue("provisioner_module")


@pytest.mark.parametrize(
    "name",
    ["DISABLE JUPYTER", "1DISABLE", "DISABLE-YUP", "D" * 65, "DISABLE_JUPYTER\n"],
)
def test_provisioner_rejects_malformed_environment_keys(provisioner_module, name: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-env", environment={name: "true"})


def test_provisioner_rejects_unusable_environment_entries(provisioner_module) -> None:
    from pydantic import ValidationError

    requests = [
        {f"KEY_{index}": "true" for index in range(33)},
        {"DISABLE_VNC": "x" * 1025},
        {"DISABLE_VNC": "true\x00"},
    ]
    for environment in requests:
        with pytest.raises(ValidationError):
            provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-env", environment=environment)


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("example$$suffix", "example$$$$suffix"),
        ("$(POD_NAME)", "$$(POD_NAME)"),
        ("plain", "plain"),
    ],
)
def test_provisioner_keeps_pod_environment_values_literal(monkeypatch, provisioner_module, written, expected) -> None:
    """Kubelet expands $(NAME) and collapses $$, so every value is escaped before it is written."""
    core = _RecordingCoreV1(event_loop_thread_id=-1, ready_after_service_reads={"sandbox-escape": 1})
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    provisioner_module.create_sandbox(
        provisioner_module.CreateSandboxRequest(
            sandbox_id="sandbox-escape",
            thread_id="thread-1",
            environment={"DISABLE_VNC": written},
        )
    )

    pod = core.created_pod_specs["sandbox-escape"]
    env = {item.name: item.value for item in (pod.spec.containers[0].env or [])}
    assert env["DISABLE_VNC"] == expected


def test_provisioner_threads_operator_environment_into_sandbox_pod(
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    fake_core_v1 = _RecordingCoreV1(
        event_loop_thread_id=-1,
        ready_after_service_reads={"sandbox-env": 1},
    )
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)

    response = provisioner_module.create_sandbox(
        provisioner_module.CreateSandboxRequest(
            sandbox_id="sandbox-env",
            thread_id="thread-1",
            environment={"DISABLE_JUPYTER": "true", "DISABLE_CODE_SERVER": "true"},
        )
    )

    assert response.status == "Running"
    pod = fake_core_v1.created_pod_specs["sandbox-env"]
    env = {item.name: item.value for item in (pod.spec.containers[0].env or [])}
    assert env["DISABLE_JUPYTER"] == "true"
    assert env["DISABLE_CODE_SERVER"] == "true"


def test_provisioner_keeps_its_own_environment_keys(monkeypatch, provisioner_module) -> None:
    core = _RecordingCoreV1(event_loop_thread_id=-1, ready_after_service_reads={"sandbox-owned": 1})
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    reserved = {
        "AIO_BASH_MAX_SESSIONS": "9999",
        "MAX_SHELL_SESSIONS": "13",
        "DEERFLOW_LARK_BROKER_URL": "http://spoofed",
    }

    provisioner_module.create_sandbox(
        provisioner_module.CreateSandboxRequest(
            sandbox_id="sandbox-owned",
            thread_id="thread-1",
            max_bash_sessions=10,
            environment={**reserved, "DISABLE_VNC": "true"},
        )
    )

    pod = core.created_pod_specs["sandbox-owned"]
    env = {item.name: item.value for item in (pod.spec.containers[0].env or [])}
    assert env["AIO_BASH_MAX_SESSIONS"] == "10"
    # The provisioner only sets the shell limit when the request carries one.
    assert "MAX_SHELL_SESSIONS" not in env
    assert "DEERFLOW_LARK_BROKER_URL" not in env
    assert env["DISABLE_VNC"] == "true"


@pytest.mark.parametrize("capacity", [1, 50, 72])
def test_provisioner_attests_bash_capacity_from_created_and_reused_pod(monkeypatch, provisioner_module, capacity):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    request = provisioner_module.CreateSandboxRequest(sandbox_id="bash-capacity", max_bash_sessions=capacity)
    response = provisioner_module.create_sandbox(request)
    assert response.max_bash_sessions == capacity
    pod = core.created_pod_specs["bash-capacity"]
    assert {item.name: item.value for item in pod.spec.containers[0].env}["AIO_BASH_MAX_SESSIONS"] == str(capacity)
    assert provisioner_module.create_sandbox(request).max_bash_sessions == capacity
    assert len(core.created_pods) == 1
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(request.model_copy(update={"max_bash_sessions": capacity + 1}))
    assert error.value.status_code == 409
    assert len(core.created_pods) == 1


def test_bash_capacity_already_exists_race_reads_winning_pod(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    # First observation misses the existing Service. The Pod creation loses
    # to a peer's default-capacity Pod, so requested capacity is not evidence.
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing", max_bash_sessions=72))
    assert error.value.status_code == 409
    assert core.created_pods == []


def test_service_failure_after_pod_already_exists_keeps_concurrent_creators_pod(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    # The fast path misses the Service, the Pod create loses the race to a
    # concurrent creator (409), then the Service create fails for an unrelated
    # reason. The Pod belongs to the winner; rolling it back would tear down
    # a sandbox another Gateway is waiting on.
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=500)))
    delete_pod = MagicMock()
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-raced"))
    assert error.value.status_code == 500
    assert "Service creation failed" in error.value.detail
    assert core.created_pods == []
    delete_pod.assert_not_called()


def test_pod_creation_failure_reports_without_rollback(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=500)))
    create_service = MagicMock()
    monkeypatch.setattr(core, "create_namespaced_service", create_service)
    delete_pod = MagicMock()
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-pod-failed"))
    assert error.value.status_code == 500
    assert "Pod creation failed" in error.value.detail
    assert core.created_pods == []
    create_service.assert_not_called()
    delete_pod.assert_not_called()


def test_service_failure_rolls_back_the_pod_this_request_created(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=500)))
    delete_pod = MagicMock()
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-own-pod"))
    assert error.value.status_code == 500
    assert "Service creation failed" in error.value.detail
    assert core.created_pods == ["sandbox-own-pod"]
    delete_pod.assert_called_once()
    args, kwargs = delete_pod.call_args
    assert args == ("sandbox-sandbox-own-pod", provisioner_module.K8S_NAMESPACE)
    preconditions = kwargs["body"].preconditions
    assert preconditions.uid == "pod-sandbox-own-pod-1"
    assert preconditions.resource_version == "1"


def test_service_failure_keeps_pod_and_original_error_when_absence_check_transports(monkeypatch, provisioner_module, caplog):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(provisioner_module, "_read_service_endpoint", lambda *_a, **_kw: None)
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=500, reason="service broke")))
    # A read timeout surfaces as a urllib3 transport error, not an ApiException.
    transport_error = urllib3.exceptions.MaxRetryError(None, "/services/sandbox-sandbox-transport-svc", "read timed out")
    monkeypatch.setattr(core, "read_namespaced_service", MagicMock(side_effect=transport_error))
    delete_pod = MagicMock()
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(provisioner_module.HTTPException) as error:
            provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-transport"))
    assert error.value.status_code == 500
    assert "service broke" in error.value.detail
    assert core.created_pods == ["sandbox-transport"]
    delete_pod.assert_not_called()
    assert any("absence" in record.message for record in caplog.records)


def test_pod_race_adoption_marks_the_pod_before_reporting_running(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    original_response = provisioner_module._sandbox_response

    def recording_response(*args, **kwargs):
        core.events.append(("response", args[0]))
        return original_response(*args, **kwargs)

    monkeypatch.setattr(provisioner_module, "_sandbox_response", recording_response)
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert response.status == "Running"
    # One best-effort mark before the URL wait and one after the final
    # attestation; both name the same Pod.
    assert core.patched_pods == ["sandbox-existing", "sandbox-existing"]
    assert core.pod_annotations["sandbox-existing"] == {"deer-flow/adopted": "pod-sandbox-existing-0"}
    patch_events = [index for index, event in enumerate(core.events) if event == ("patch", "sandbox-existing")]
    response_index = core.events.index(("response", "sandbox-existing"))
    assert patch_events[0] < response_index
    assert response_index < patch_events[1]


def test_pod_race_pre_adoption_keeps_the_pod_when_a_rollback_runs_during_the_url_wait(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    access_url_calls = 0
    marks_seen_during_wait = []

    def access_url(*_args, **_kwargs):
        nonlocal access_url_calls
        access_url_calls += 1
        if access_url_calls == 1:
            return None
        # A concurrent creator's rollback runs during the access-URL wait. The
        # pre-adoption mark written before the wait carries the attested UID, so
        # the rollback keeps the Pod.
        marks_seen_during_wait.append(dict(core.pod_annotations.get("sandbox-existing", {})))
        provisioner_module._delete_pod_unless_adopted("sandbox-existing", expected_uid="pod-sandbox-existing-0")
        return _node_port_service("sandbox-existing"), "http://sandbox"

    monkeypatch.setattr(provisioner_module, "_read_service_endpoint", access_url)
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert response.status == "Running"
    assert core.deleted_pods == []
    # The mark present during the wait is the Pod UID, not a bare "true": a
    # later replacement under the same name must not inherit it.
    assert marks_seen_during_wait == [{"deer-flow/adopted": "pod-sandbox-existing-0"}]


def test_pod_race_pre_adoption_failure_does_not_block_the_final_adoption(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    original_patch = core.patch_namespaced_pod
    patch_calls = 0

    def fail_first_patch(name, namespace, body):
        nonlocal patch_calls
        patch_calls += 1
        if patch_calls == 1:
            raise ApiException(status=500)
        return original_patch(name, namespace, body)

    monkeypatch.setattr(core, "patch_namespaced_pod", MagicMock(side_effect=fail_first_patch))
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    # The best-effort pre-adoption failed, but the final attestation still
    # marks the Pod and reports it Running.
    assert response.status == "Running"
    assert core.patched_pods == ["sandbox-existing"]
    assert core.pod_annotations["sandbox-existing"] == {"deer-flow/adopted": "pod-sandbox-existing-0"}


def test_pod_race_pre_adoption_read_failure_does_not_block_the_final_adoption(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    original_read = core.read_namespaced_pod
    read_calls = 0

    def fail_first_read(name, namespace):
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            raise ApiException(status=500)
        return original_read(name, namespace)

    monkeypatch.setattr(core, "read_namespaced_pod", MagicMock(side_effect=fail_first_read))
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    # The pre-adoption read failed, but the final attestation still reads the
    # Pod, marks it, and reports it Running.
    assert response.status == "Running"
    assert core.patched_pods == ["sandbox-existing"]
    assert core.pod_annotations["sandbox-existing"] == {"deer-flow/adopted": "pod-sandbox-existing-0"}


def test_pod_race_pre_adoption_read_transport_error_does_not_block_the_final_adoption(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    original_read = core.read_namespaced_pod
    read_calls = 0

    def transport_first_read(name, namespace):
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            raise urllib3.exceptions.MaxRetryError(None, name, "read timed out")
        return original_read(name, namespace)

    monkeypatch.setattr(core, "read_namespaced_pod", MagicMock(side_effect=transport_first_read))
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    # A transport error while pre-adopting is best-effort; the final attestation
    # still marks the Pod and reports it Running.
    assert response.status == "Running"
    assert core.patched_pods == ["sandbox-existing"]
    assert core.pod_annotations["sandbox-existing"] == {"deer-flow/adopted": "pod-sandbox-existing-0"}


def test_pod_race_pre_adoption_patch_transport_error_does_not_block_the_final_adoption(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    original_patch = core.patch_namespaced_pod
    patch_calls = 0

    def transport_first_patch(name, namespace, body):
        nonlocal patch_calls
        patch_calls += 1
        if patch_calls == 1:
            raise urllib3.exceptions.MaxRetryError(None, name, "patch timed out")
        return original_patch(name, namespace, body)

    monkeypatch.setattr(core, "patch_namespaced_pod", MagicMock(side_effect=transport_first_patch))
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    # A transport error while pre-adopting is best-effort; the final attestation
    # still marks the Pod and reports it Running.
    assert response.status == "Running"
    assert core.patched_pods == ["sandbox-existing"]
    assert core.pod_annotations["sandbox-existing"] == {"deer-flow/adopted": "pod-sandbox-existing-0"}


def test_adoption_mark_failure_reports_instead_of_running(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    monkeypatch.setattr(core, "patch_namespaced_pod", MagicMock(side_effect=ApiException(status=404, reason="gone")))
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert error.value.status_code == 500
    assert "Could not adopt Pod" in error.value.detail


def test_fast_path_marks_the_existing_pod_before_reporting_running(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert response.status == "Running"
    assert core.patched_pods == ["sandbox-existing"]
    assert core.pod_annotations["sandbox-existing"] == {"deer-flow/adopted": "pod-sandbox-existing-0"}
    assert core.created_pods == []


def test_fast_path_does_not_report_a_terminating_pod_without_requirements(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.terminating_pods.add("sandbox-existing")
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert error.value.status_code == 409
    assert "terminating" in error.value.detail
    # The status check rejects before writing a mark to a Pod that is going away.
    assert core.patched_pods == []


def test_fast_path_does_not_report_a_terminating_pod_with_capacity_requirements(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.terminating_pods.add("sandbox-existing")
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing", max_shell_sessions=10))
    # With requirements, _sandbox_response itself rejects the terminating Pod
    # before the create-level check runs; either way the result is 409.
    assert error.value.status_code == 409
    assert "terminating" in error.value.detail
    assert core.patched_pods == []


def test_fast_path_does_not_report_running_when_the_pod_started_terminating(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    original_response = provisioner_module._sandbox_response

    def delete_after_attestation(*args, **kwargs):
        # The response is attested as Running, then the concurrent rollback's
        # delete commits before the adoption mark. Kubernetes still accepts a
        # metadata patch on a terminating Pod, so the mark alone would not
        # stop this request from reporting a sandbox that is going away.
        response = original_response(*args, **kwargs)
        core.terminating_pods.add("sandbox-existing")
        return response

    monkeypatch.setattr(provisioner_module, "_sandbox_response", delete_after_attestation)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert error.value.status_code == 409
    assert "terminating" in error.value.detail


def test_fast_path_does_not_report_running_or_overwrite_a_peers_mark_when_the_pod_was_replaced(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    original_response = provisioner_module._sandbox_response

    def replace_after_attestation(*args, **kwargs):
        # The attested Pod is gone and another create owns the same name by
        # the time the adoption patch would land.
        response = original_response(*args, **kwargs)
        core.pod_uids["sandbox-existing"] = "pod-sandbox-existing-replacement"
        core.pod_annotations["sandbox-existing"] = {"deer-flow/adopted": "pod-sandbox-existing-replacement"}
        return response

    monkeypatch.setattr(provisioner_module, "_sandbox_response", replace_after_attestation)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert error.value.status_code == 409
    assert "replaced" in error.value.detail
    # The name now addresses the replacement, which carries the replacement
    # creator's mark. The patch carries the attested UID in metadata.uid, so
    # the API server rejects it and the replacement's mark must survive.
    assert core.patched_pods == []
    assert core.pod_annotations["sandbox-existing"] == {"deer-flow/adopted": "pod-sandbox-existing-replacement"}


def test_fast_path_mark_preserves_other_annotations(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.pod_annotations["sandbox-existing"] = {"peer/note": "keep"}
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert response.status == "Running"
    # Strategic merge adds the adoption key; it does not replace the map.
    assert core.pod_annotations["sandbox-existing"] == {
        "peer/note": "keep",
        "deer-flow/adopted": "pod-sandbox-existing-0",
    }


def test_pod_race_adoption_does_not_report_a_terminating_pod_without_requirements(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    # No capacity requirement is sent, so _sandbox_response returns the phase
    # as data instead of raising. A create still must not report it as ready.
    core.terminating_pods.add("sandbox-existing")
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert error.value.status_code == 409
    assert "terminating" in error.value.detail
    assert core.patched_pods == []


def test_pod_race_adoption_does_not_report_running_when_the_pod_started_terminating(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    original_response = provisioner_module._sandbox_response

    def terminate_after_attestation(*args, **kwargs):
        response = original_response(*args, **kwargs)
        core.terminating_pods.add("sandbox-existing")
        return response

    monkeypatch.setattr(provisioner_module, "_sandbox_response", terminate_after_attestation)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert error.value.status_code == 409
    assert "terminating" in error.value.detail


def test_pod_race_adoption_does_not_report_running_when_the_pod_was_replaced(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    original_response = provisioner_module._sandbox_response

    def replace_after_attestation(*args, **kwargs):
        response = original_response(*args, **kwargs)
        core.pod_uids["sandbox-existing"] = "pod-sandbox-existing-replacement"
        core.pod_annotations.pop("sandbox-existing", None)
        return response

    monkeypatch.setattr(provisioner_module, "_sandbox_response", replace_after_attestation)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert error.value.status_code == 409
    assert "replaced" in error.value.detail
    # Only the pre-adoption mark of the Pod that was attested; the final mark
    # must not land on the replacement under the same name.
    assert core.patched_pods == ["sandbox-existing"]
    assert "sandbox-existing" not in core.pod_annotations


def test_create_does_not_report_running_for_a_self_created_pod_that_was_already_terminating(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.terminating_pods.add("sandbox-new")
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-new"))
    assert error.value.status_code == 409
    assert "terminating" in error.value.detail
    assert core.created_pods == ["sandbox-new"]


def test_create_marks_a_replacement_of_the_pod_it_created_before_reporting_running(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    original_response = provisioner_module._sandbox_response

    def replace_created_pod(*args, **kwargs):
        # The Pod this request created is gone by the time it reads the
        # response; another create owns the name. The response is still valid,
        # but the replacement must carry the adoption mark.
        core.pod_uids["sandbox-new"] = "pod-sandbox-new-replacement"
        return original_response(*args, **kwargs)

    monkeypatch.setattr(provisioner_module, "_sandbox_response", replace_created_pod)
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-new"))
    assert response.status == "Running"
    assert response.container_id == "pod-sandbox-new-replacement"
    assert core.patched_pods == ["sandbox-new"]
    assert core.pod_annotations["sandbox-new"] == {"deer-flow/adopted": "pod-sandbox-new-replacement"}


def test_create_a_new_pod_does_not_patch_it(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-new"))
    assert response.status == "Running"
    # A create that keeps the Pod it created needs no adoption mark.
    assert core.patched_pods == []


def test_fast_path_adoption_mark_failure_reports_instead_of_running(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(core, "patch_namespaced_pod", MagicMock(side_effect=ApiException(status=500, reason="patch broke")))
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert error.value.status_code == 500
    assert "Could not adopt Pod" in error.value.detail


def test_rollback_keeps_pod_adopted_after_its_read_before_the_delete(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=500)))
    original_delete = core.delete_namespaced_pod

    def adopt_then_delete(name, namespace, body=None):
        # A peer adopts the Pod after this request confirmed the Service absent.
        core.patch_namespaced_pod(name, namespace, {"metadata": {"annotations": {"deer-flow/adopted": "true"}}})
        return original_delete(name, namespace, body=body)

    delete_pod = MagicMock(side_effect=adopt_then_delete)
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-adopted"))
    assert error.value.status_code == 500
    assert core.created_pods == ["sandbox-adopted"]
    assert core.deleted_pods == []


def test_rollback_keeps_pod_when_adoption_lands_before_its_read(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=500)))
    original_read = core.read_namespaced_pod

    def adopt_before_read(name, namespace):
        # A peer adopts the Pod after the 404 absence check but before the
        # rollback reads it. The new resourceVersion alone would satisfy the
        # delete precondition, so only the adoption mark can keep the Pod.
        core.patch_namespaced_pod(name, namespace, {"metadata": {"annotations": {"deer-flow/adopted": "true"}}})
        return original_read(name, namespace)

    monkeypatch.setattr(core, "read_namespaced_pod", MagicMock(side_effect=adopt_before_read))
    delete_pod = MagicMock()
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-mark-first"))
    assert error.value.status_code == 500
    delete_pod.assert_not_called()


def test_rollback_delete_transport_error_keeps_original_service_error(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=500, reason="service broke")))
    transport_error = urllib3.exceptions.MaxRetryError(None, "/pods/sandbox-sandbox-delete-transport", "timed out")
    monkeypatch.setattr(core, "delete_namespaced_pod", MagicMock(side_effect=transport_error))
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-delete-transport"))
    assert error.value.status_code == 500
    assert "service broke" in error.value.detail


def test_create_sweeps_only_unserviced_pods_past_the_grace_period(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1, ready_after_service_reads={"sandbox-sweep": 1})
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    now = datetime.now(UTC)
    old = now - timedelta(seconds=provisioner_module._ORPHAN_POD_GRACE_SECONDS + 60)
    young = now - timedelta(seconds=60)
    core.pod_shell_capacities["sandbox-old"] = 10
    core.pod_uids["sandbox-old"] = "pod-sandbox-old-listed"
    core.listed_pods = [
        SimpleNamespace(metadata=SimpleNamespace(name="sandbox-sandbox-old", uid="pod-sandbox-old-listed", labels={"sandbox-id": "sandbox-old"}, creation_timestamp=old)),
        SimpleNamespace(metadata=SimpleNamespace(name="sandbox-sandbox-young", uid="pod-sandbox-young-listed", labels={"sandbox-id": "sandbox-young"}, creation_timestamp=young)),
        SimpleNamespace(metadata=SimpleNamespace(name="sandbox-sandbox-listed", uid="pod-sandbox-listed-listed", labels={"sandbox-id": "sandbox-listed"}, creation_timestamp=old)),
    ]
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-sweep"))
    assert response.status == "Running"
    assert core.deleted_pods == ["sandbox-old"]


def test_create_sweep_keeps_orphan_adopted_between_listing_and_delete(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1, ready_after_service_reads={"sandbox-sweep": 1})
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    old = datetime.now(UTC) - timedelta(seconds=provisioner_module._ORPHAN_POD_GRACE_SECONDS + 60)
    core.pod_shell_capacities["sandbox-old"] = 10
    core.pod_uids["sandbox-old"] = "pod-sandbox-old-listed"
    core.listed_pods = [
        SimpleNamespace(metadata=SimpleNamespace(name="sandbox-sandbox-old", uid="pod-sandbox-old-listed", labels={"sandbox-id": "sandbox-old"}, creation_timestamp=old)),
    ]
    original_read = core.read_namespaced_pod

    def adopt_before_read(name, namespace):
        # The list said unserviced, but a peer adopted the Pod before the
        # sweep re-read it. Deleting from the stale list would tear that
        # sandbox down.
        if name == "sandbox-sandbox-old":
            core.patch_namespaced_pod(name, namespace, {"metadata": {"annotations": {"deer-flow/adopted": "true"}}})
        return original_read(name, namespace)

    monkeypatch.setattr(core, "read_namespaced_pod", MagicMock(side_effect=adopt_before_read))
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-sweep"))
    assert response.status == "Running"
    assert core.patched_pods == ["sandbox-old"]
    assert core.deleted_pods == []


def test_create_sweep_keeps_a_replaced_pod(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1, ready_after_service_reads={"sandbox-sweep": 1})
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    old = datetime.now(UTC) - timedelta(seconds=provisioner_module._ORPHAN_POD_GRACE_SECONDS + 60)
    core.listed_pods = [
        SimpleNamespace(metadata=SimpleNamespace(name="sandbox-sandbox-old", uid="pod-sandbox-old-listed", labels={"sandbox-id": "sandbox-old"}, creation_timestamp=old)),
    ]
    # The listed Pod is gone by the time the sweep re-reads the name: another
    # create has replaced it. The list's age and UID no longer describe the
    # object under that name, so the sweep must not delete it.
    core.pod_uids["sandbox-old"] = "pod-sandbox-old-replacement"
    core.pod_shell_capacities["sandbox-old"] = 10
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-sweep"))
    assert response.status == "Running"
    assert core.deleted_pods == []


def test_create_sweep_rechecks_the_service_after_listing(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1, ready_after_service_reads={"sandbox-sweep": 1})
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    old = datetime.now(UTC) - timedelta(seconds=provisioner_module._ORPHAN_POD_GRACE_SECONDS + 60)
    core.pod_shell_capacities["sandbox-old"] = 10
    core.pod_uids["sandbox-old"] = "pod-sandbox-old-listed"
    core.listed_pods = [
        SimpleNamespace(metadata=SimpleNamespace(name="sandbox-sandbox-old", uid="pod-sandbox-old-listed", labels={"sandbox-id": "sandbox-old"}, creation_timestamp=old)),
    ]
    original_read = core.read_namespaced_service

    def read_service_with_late_restore(name, namespace):
        # The Service list predates a Service that was created or restored
        # after it. Deleting from the stale list would tear down the sandbox
        # that Service now addresses.
        if _sandbox_id_from_service_name(name) == "sandbox-old":
            return _node_port_service("sandbox-old")
        return original_read(name, namespace)

    monkeypatch.setattr(core, "read_namespaced_service", MagicMock(side_effect=read_service_with_late_restore))
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-sweep"))
    assert response.status == "Running"
    assert core.deleted_pods == []


def test_create_sweep_keeps_pod_when_the_service_recheck_transports(monkeypatch, provisioner_module, caplog):
    core = _RecordingCoreV1(event_loop_thread_id=-1, ready_after_service_reads={"sandbox-sweep": 1})
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    old = datetime.now(UTC) - timedelta(seconds=provisioner_module._ORPHAN_POD_GRACE_SECONDS + 60)
    core.pod_shell_capacities["sandbox-old"] = 10
    core.pod_uids["sandbox-old"] = "pod-sandbox-old-listed"
    core.listed_pods = [
        SimpleNamespace(metadata=SimpleNamespace(name="sandbox-sandbox-old", uid="pod-sandbox-old-listed", labels={"sandbox-id": "sandbox-old"}, creation_timestamp=old)),
    ]
    original_read = core.read_namespaced_service

    def read_service_transport(name, namespace):
        if _sandbox_id_from_service_name(name) == "sandbox-old":
            raise urllib3.exceptions.MaxRetryError(None, name, "read timed out")
        return original_read(name, namespace)

    monkeypatch.setattr(core, "read_namespaced_service", MagicMock(side_effect=read_service_transport))
    with caplog.at_level(logging.WARNING):
        response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-sweep"))
    assert response.status == "Running"
    assert core.deleted_pods == []
    assert any("absence" in record.message for record in caplog.records)


def test_create_sweep_skips_the_requested_sandbox(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1, ready_after_service_reads={"sandbox-sweep": 1})
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    old = datetime.now(UTC) - timedelta(seconds=provisioner_module._ORPHAN_POD_GRACE_SECONDS + 60)
    core.listed_pods = [
        SimpleNamespace(metadata=SimpleNamespace(name="sandbox-sandbox-sweep", uid="pod-sandbox-sweep-listed", labels={"sandbox-id": "sandbox-sweep"}, creation_timestamp=old)),
    ]
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-sweep"))
    assert response.status == "Running"
    assert "sandbox-sweep" not in core.deleted_pods


def test_service_failure_keeps_pod_when_service_committed_despite_the_error(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-svc-committed"] = 2
    # The Service write commits even though the create call reports an error.
    # A peer can already serve this Pod through it, so it must not be rolled
    # back.
    core.service_sandboxes.add("sandbox-svc-committed")
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=500)))
    delete_pod = MagicMock()
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-svc-committed"))
    assert error.value.status_code == 500
    assert core.created_pods == ["sandbox-svc-committed"]
    delete_pod.assert_not_called()


def test_service_failure_keeps_pod_when_service_state_is_unknown(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(provisioner_module, "_read_service_endpoint", lambda *_a, **_kw: None)
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=500)))
    # The read-back also fails, so absence cannot be confirmed.
    monkeypatch.setattr(core, "read_namespaced_service", MagicMock(side_effect=ApiException(status=500)))
    delete_pod = MagicMock()
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-svc-unknown"))
    assert error.value.status_code == 500
    assert core.created_pods == ["sandbox-svc-unknown"]
    delete_pod.assert_not_called()


def test_double_already_exists_race_reads_winner_without_rollback(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    core.ready_after_service_reads["sandbox-existing"] = 2
    monkeypatch.setattr(core, "create_namespaced_pod", MagicMock(side_effect=ApiException(status=409)))
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=409)))
    delete_pod = MagicMock()
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing"))
    assert response.status == "Running"
    assert core.created_pods == []
    delete_pod.assert_not_called()


@pytest.mark.parametrize("path", ["new", "pod-race", "stale-service", "replacement", "existing-legacy", "existing-stale"])
def test_create_preserves_service_creation_proof(monkeypatch, provisioner_kubernetes, path):
    from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend
    from deerflow.sandbox.exceptions import SandboxRecoveryDeferredError

    state = provisioner_kubernetes
    mod = state.module
    sid = "binding-cold"
    monkeypatch.setattr(mod, "SANDBOX_SERVICE_TYPE", "NodePort")
    pod = state.api_client.sanitize_for_serialization(mod._build_pod(sid, sid))
    pod["metadata"]["uid"] = "pod-existing"
    pod["status"] = {
        "phase": "Running",
        "conditions": [{"type": "Ready", "status": "True"}],
        "containerStatuses": [{"name": "sandbox", "image": "sandbox", "imageID": "sandbox", "ready": True, "restartCount": 0}],
    }
    service = state.api_client.sanitize_for_serialization(mod._build_service(sid, pod_uid="retired"))
    service["metadata"].update(uid="service-a", resourceVersion="1")
    service["metadata"]["annotations"]["peer/note"] = "keep"
    service["spec"]["ports"][0]["nodePort"] = 31001
    state.pod = deepcopy(pod) if path in {"pod-race", "existing-legacy", "existing-stale"} else None
    state.service = deepcopy(service) if path in {"stale-service", "existing-legacy", "existing-stale"} else None
    if path == "existing-legacy":
        del state.service["metadata"]["annotations"]["deer-flow/pod-uid"]
    original_annotations = deepcopy(state.service["metadata"]["annotations"]) if state.service else None
    state.created_pod = False
    state.replaced = False
    root = f"/api/v1/namespaces/{mod.K8S_NAMESPACE}"
    pod_path = f"{root}/pods/{mod._pod_name(sid)}"
    service_path = f"{root}/services/{mod._svc_name(sid)}"

    def dispatch(method, request_path, body):
        if method == "GET":
            if request_path == service_path:
                if path == "replacement" and state.created_pod and not state.replaced:
                    state.pod["metadata"]["uid"] = "pod-successor"
                    state.replaced = True
                resource = state.service
            elif request_path == pod_path:
                resource = state.pod
            elif request_path == f"{root}/services":
                return 200, {"kind": "ServiceList", "items": [state.service] if state.service else []}
            else:
                assert request_path == f"{root}/pods"
                return 200, {"kind": "PodList", "items": []}
            return (200, resource) if resource else (404, {"kind": "Status"})
        if method == "POST" and request_path == f"{root}/pods":
            if state.pod:
                return 409, {"kind": "Status"}
            state.pod = deepcopy(body)
            state.pod["metadata"]["uid"] = "pod-created"
            state.pod["status"] = deepcopy(pod["status"])
            state.created_pod = True
            return 201, state.pod
        if method == "POST" and request_path == f"{root}/services":
            if state.service:
                return 409, {"kind": "Status"}
            state.service = deepcopy(body)
            state.service["metadata"].update(uid="service-a", resourceVersion="1")
            state.service["spec"]["ports"][0]["nodePort"] = 31001
            return 201, state.service
        assert method == "PATCH" and request_path == pod_path, (method, request_path, body)
        assert body["metadata"]["uid"] == state.pod["metadata"]["uid"]
        state.pod["metadata"].setdefault("annotations", {}).update(body["metadata"]["annotations"])
        return 200, state.pod

    state.dispatch = dispatch
    created = mod.create_sandbox(mod.CreateSandboxRequest(sandbox_id=sid))
    assert created.container_id == state.pod["metadata"]["uid"]
    assert created.service_pod_uid == (created.container_id if path == "new" else None)
    assert not any(method in {"PATCH", "PUT", "DELETE"} and request_path == service_path for method, request_path, _ in state.calls)
    if original_annotations is not None:
        assert state.service["metadata"]["annotations"] == original_annotations
    for method, request_path, body in state.calls:
        if method == "POST" and request_path == f"{root}/services":
            assert (body["metadata"].get("annotations") or {}).get("deer-flow/pod-uid") == ("pod-created" if state.created_pod else None)
    if path == "replacement":
        assert state.replaced

    requests_seen = []

    def send(adapter, request, **kwargs):
        requests_seen.append((request.method, request.url))
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        if request.url == f"http://provisioner:8002/api/sandboxes/{sid}":
            payload = mod.get_sandbox(sid).model_dump()
        else:
            assert request.url == f"{created.sandbox_url}/v1/sandbox"
            payload = {}
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    backend = RemoteSandboxBackend("http://provisioner:8002")
    cold_start = len(state.calls)
    if path == "new":
        candidate = backend.discover(sid)
        assert candidate is not None and candidate.generation == created.container_id
        backend.probe_discovered(candidate)
        backend.recheck_discovered(candidate)
        assert len(requests_seen) == 3
    else:
        with pytest.raises(SandboxRecoveryDeferredError, match="Service binding is unverified"):
            backend.discover(sid)
        assert len(requests_seen) == 1
    assert all(method == "GET" for method, _, _ in state.calls[cold_start:])


def test_service_already_exists_keeps_the_pod_this_request_created(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1, ready_after_service_reads={"sandbox-svc-raced": 1})
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    # This request wins the Pod race but loses the Service race. The winner's
    # Service selects the Pod by sandbox-id label, so the fresh Pod is adopted
    # and must not be rolled back.
    core.service_sandboxes.add("sandbox-svc-raced")
    monkeypatch.setattr(core, "create_namespaced_service", MagicMock(side_effect=ApiException(status=409)))
    delete_pod = MagicMock()
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    response = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-svc-raced"))
    assert response.status == "Running"
    assert core.created_pods == ["sandbox-svc-raced"]
    delete_pod.assert_not_called()


def test_broker_request_without_image_cannot_mount_credentials(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(provisioner_module, "LARK_CLI_BROKER_IMAGE", "")
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="new-sandbox", provision_lark_cli_broker=True))
    assert error.value.status_code == 503
    assert core.created_pods == []


def test_broker_request_cannot_reuse_non_broker_pod(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(provisioner_module, "LARK_CLI_BROKER_IMAGE", "broker-image")
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing", provision_lark_cli_broker=True))
    assert error.value.status_code == 409
    assert core.created_pods == []
    assert "sandbox-existing" in core.service_sandboxes


def test_stale_negative_capability_cannot_bypass_configured_broker(monkeypatch, provisioner_module):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(provisioner_module, "LARK_CLI_BROKER_IMAGE", "broker-image")
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="new-sandbox", provision_lark_cli_runtime=True, provision_lark_cli_broker=False))
    assert error.value.status_code == 409
    assert core.created_pods == []


def test_provisioner_rejects_insufficient_capacity_without_replacing_existing_pod(
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    fake_core_v1 = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)
    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(
            provisioner_module.CreateSandboxRequest(
                sandbox_id="sandbox-existing",
                thread_id="thread-1",
                max_shell_sessions=13,
            )
        )

    assert error.value.status_code == 409
    assert "capacity" in error.value.detail
    assert fake_core_v1.created_pods == []
    assert fake_core_v1.pod_shell_capacities["sandbox-existing"] == 10
    assert "sandbox-existing" in fake_core_v1.service_sandboxes


def test_capacity_replacement_recovers_when_service_outlives_old_pod(monkeypatch, provisioner_module):
    """A create racing asynchronous deletion can leave a Service without a Pod."""
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    core.pod_shell_capacities.pop("sandbox-existing")
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    def existing_service(*_args):
        raise ApiException(status=409)

    monkeypatch.setattr(core, "create_namespaced_service", existing_service)
    result = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing", thread_id="thread-a", max_shell_sessions=13))
    assert result.max_shell_sessions == 13
    assert core.created_pods == ["sandbox-existing"]
    assert "sandbox-existing" in core.service_sandboxes


@pytest.mark.parametrize("failure", [ApiException(status=403), ApiException(status=503), RuntimeError("invalid persisted capacity")])
def test_capacity_read_failure_does_not_authorize_creation(monkeypatch, provisioner_module, failure):
    core = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(provisioner_module, "_pod_shell_capacity", MagicMock(side_effect=failure))

    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-existing", max_shell_sessions=13))

    assert error.value.status_code == 500
    assert core.created_pods == []
    assert core.pod_shell_capacities["sandbox-existing"] == 10
    assert "sandbox-existing" in core.service_sandboxes


def test_list_sandboxes_raises_on_invalid_capacity_metadata(
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    fake_core_v1 = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)

    def invalid_capacity(_sandbox_id: str) -> int:
        raise RuntimeError("invalid capacity")

    monkeypatch.setattr(
        provisioner_module,
        "_pod_shell_capacity",
        invalid_capacity,
    )

    with pytest.raises(provisioner_module.HTTPException) as exc_info:
        provisioner_module.list_sandboxes()

    assert exc_info.value.status_code == 500
    assert "invalid capacity" in exc_info.value.detail
    assert exc_info.value.error_code == "pod_metadata_invalid"
    assert exc_info.value.sandbox_id == "sandbox-listed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("async_acquire", "reset_grace"),
    [
        pytest.param(False, False, id="sync"),
        pytest.param(True, False, id="async"),
        pytest.param(False, True, id="sync-reset-grace"),
        pytest.param(True, True, id="async-reset-grace"),
    ],
)
async def test_capacity_upgrade_preserves_peer_pod_after_discovery_error(monkeypatch, tmp_path, provisioner_module, async_acquire, reset_grace):
    """Discovery failure must not bypass ownership; a later safe retry replaces."""
    from test_sandbox_orphan_reconciliation import _make_provider_for_reconciliation, _make_shared_ownership_store

    from deerflow.community.aio_sandbox import aio_sandbox_provider as provider_mod
    from deerflow.community.aio_sandbox import remote_backend as remote_mod
    from deerflow.config.paths import Paths
    from deerflow.sandbox.ownership import compute_lease_ttl

    shared = _make_shared_ownership_store()
    old = _make_provider_for_reconciliation(worker_id="old-gateway", store=shared)
    new = _make_provider_for_reconciliation(worker_id="new-gateway", store=shared)
    sid = "sandbox-existing"
    old._publish_ownership(sid)
    new._backend = remote_mod.RemoteSandboxBackend("http://provisioner:8002", max_shell_sessions=13)
    core = _RecordingCoreV1(event_loop_thread_id=threading.get_ident())
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    deleted_under_lease = []
    discovery_failed = False
    original_read_service = core.read_namespaced_service
    original_read_pod = core.read_namespaced_pod

    def read_service(*args):
        service = original_read_service(*args)
        service.metadata.annotations = {"deer-flow/pod-uid": core._pod_uid(sid)}
        service.metadata.uid = "service-a"
        service.metadata.resource_version = "1"
        service.spec.selector = {"sandbox-id": sid}
        return service

    def read_pod(*args):
        pod = original_read_pod(*args)
        pod.status.conditions = [SimpleNamespace(type="Ready", status="True")]
        pod.status.container_statuses = [SimpleNamespace(name="sandbox", ready=True)]
        return pod

    original_delete_service = core.delete_namespaced_service

    def delete_service(name, namespace, body):
        assert body.preconditions.uid == "service-a"
        assert body.preconditions.resource_version == "1"
        original_delete_service(name, namespace)

    monkeypatch.setattr(core, "read_namespaced_service", read_service)
    monkeypatch.setattr(core, "read_namespaced_pod", read_pod)
    monkeypatch.setattr(core, "delete_namespaced_service", delete_service)
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: SimpleNamespace(status_code=200))

    def response(status, payload):
        result = requests.Response()
        result.status_code = status
        result._content = json.dumps(payload).encode()
        return result

    def get(_url, **_kwargs):
        nonlocal discovery_failed
        if not discovery_failed:
            discovery_failed = True
            return response(503, {"detail": "temporarily unavailable"})
        try:
            result = provisioner_module.sandbox_presence(sid) if _url.endswith("/presence") else provisioner_module.get_sandbox(sid)
            return response(200, result.model_dump())
        except provisioner_module.HTTPException as exc:
            return response(exc.status_code, {"detail": exc.detail})

    def post(_url, *, json, **_kwargs):
        assert deleted_under_lease, "a failed status read must not start a create"
        return response(200, provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(**json)).model_dump())

    def delete(url, **kwargs):
        assert url.endswith(f"/{sid}/recovery")
        assert kwargs["params"] == {"pod_uid": core._pod_uid(sid)}
        deleted_under_lease.append((shared.owner(sid), old._ownership.claim(sid)))
        return response(200, provisioner_module.destroy_sandbox_generation(sid, **kwargs["params"]))

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "delete", delete)
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda _uid: False)
    monkeypatch.setattr(provider_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(provider_mod, "wait_for_sandbox_ready", lambda *_a, **_kw: True)
    monkeypatch.setattr(provider_mod, "wait_for_sandbox_ready_async", AsyncMock(return_value=True))
    monkeypatch.setattr(provider_mod, "AioSandbox", MagicMock())
    monkeypatch.setattr(new, "_get_extra_mounts", lambda *_a, **_kw: [])
    monkeypatch.setattr(new, "_lark_integration_active", lambda *_a: False)
    monkeypatch.setattr(new, "_lark_broker_active", lambda *_a: False)

    async def acquire():
        if async_acquire:
            return await new._discover_or_create_with_lock_async("thread-a", sid, user_id="user-a")
        return await asyncio.to_thread(new._discover_or_create_with_lock, "thread-a", sid, user_id="user-a")

    try:
        with pytest.raises(provider_mod.SandboxRecoveryDeferredError):
            await acquire()
        assert core.pod_shell_capacities[sid] == 10
        assert core.created_pods == []
        assert sid in core.service_sandboxes
        assert shared.owner(sid) == "old-gateway"

        with pytest.raises(provider_mod.SandboxRecoveryDeferredError):
            await acquire()
        old._ownership.release(sid)
        with pytest.raises(provider_mod.SandboxRecoveryDeferredError):
            await acquire()
        assert deleted_under_lease == []

        new._unowned_since[sid] = (time.time() - compute_lease_ttl(new._ownership_config) - 1, core.pod_uids[sid])
        if reset_grace:
            reserve = new._reserve_untracked_teardown

            def reserve_then_reset(sandbox_id, *, grace_epoch=None):
                assert grace_epoch is not None
                assert reserve(sandbox_id, grace_epoch=grace_epoch)
                with new._lock:
                    new._clear_grace_locked(sandbox_id)
                return True

            monkeypatch.setattr(new, "_reserve_untracked_teardown", reserve_then_reset)
            with pytest.raises(provider_mod.SandboxRecoveryDeferredError, match="recovery grace was reset"):
                await acquire()
            assert deleted_under_lease == []
            assert core.created_pods == []
            assert core.pod_shell_capacities[sid] == 10
            assert shared.owner(sid) is None
            assert sid not in new._local_teardown
            return

        assert await acquire() == sid
        assert deleted_under_lease == [("new-gateway", False)]
        assert core.created_pods == [sid]
        assert core.pod_shell_capacities[sid] == 13
        assert shared.owner(sid) == "new-gateway"
    finally:
        old._acquire_serializer.close()
        new._acquire_serializer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
async def test_quarantined_pod_cleanup_recovers_after_partial_delete(monkeypatch, tmp_path, provisioner_module, async_acquire):
    """A lost Service must not strand the fenced Pod after a temporary delete failure."""
    from test_sandbox_orphan_reconciliation import _make_provider_for_reconciliation

    from deerflow.community.aio_sandbox import aio_sandbox_provider as provider_mod
    from deerflow.community.aio_sandbox import remote_backend as remote_mod
    from deerflow.community.aio_sandbox.quarantine import SandboxQuarantine
    from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo
    from deerflow.config.paths import Paths

    provider = _make_provider_for_reconciliation()
    sid = "sandbox-existing"
    core = _RecordingCoreV1(event_loop_thread_id=threading.get_ident())
    old_info = SandboxInfo(sid, "http://sandbox", container_id="old-pod")
    provider._backend = remote_mod.RemoteSandboxBackend("http://provisioner:8002")
    provider._quarantine = SandboxQuarantine(tmp_path / "quarantine", "provisioner")
    sandbox = MagicMock()
    sandbox.requires_container_recycle = True
    provider._sandboxes[sid] = sandbox
    provider._sandbox_infos[sid] = old_info
    provider._thread_sandboxes[("user-a", "thread-a")] = sid
    provider._active_sandbox_identity[sid] = ("user-a", "thread-a")
    provider._publish_ownership(sid)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    monkeypatch.setattr(provider_mod, "get_paths", lambda: Paths(base_dir=tmp_path / "state"))
    monkeypatch.setattr(provider, "_ensure_skills_projection", lambda *_args: None)
    monkeypatch.setattr(provider, "_thread_skill_projection_active", lambda *_args: False)
    monkeypatch.setattr(provider, "_sandbox_id_for_thread", lambda *_args: sid)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(provider, "_lark_integration_active", lambda *_args: False)
    monkeypatch.setattr(provider, "_lark_broker_active", lambda *_args: False)
    monkeypatch.setattr(provider_mod, "wait_for_sandbox_ready", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(provider_mod, "wait_for_sandbox_ready_async", AsyncMock(return_value=True))
    monkeypatch.setattr(provider_mod, "AioSandbox", MagicMock())
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda _uid: False)
    original_read_pod = core.read_namespaced_pod
    original_read_service = core.read_namespaced_service
    original_delete_pod = core.delete_namespaced_pod
    original_delete_service = core.delete_namespaced_service
    deleted_under_fence = []

    def read_pod(*args):
        pod = original_read_pod(*args)
        if not core.created_pods:
            pod.metadata.uid = old_info.container_id
        return pod

    def read_service(*args):
        service = original_read_service(*args)
        if not core.created_pods:
            service.metadata.uid = "service-uid"
            service.metadata.resource_version = "1"
            service.metadata.annotations = {"deer-flow/pod-uid": old_info.container_id}
        return service

    def delete_service(*args, body=None):
        if body is not None:
            assert body.preconditions.uid == "service-uid"
        original_delete_service(*args)

    def delete_pod(*args, body=None):
        deleted_under_fence.append((provider._ownership.owner(sid), sid in provider._local_teardown))
        if body is not None:
            assert body.preconditions.uid == old_info.container_id
        if len(deleted_under_fence) == 1:
            raise ApiException(status=503, reason="temporary Kubernetes outage")
        original_delete_pod(*args)

    def response(status, payload):
        result = requests.Response()
        result.status_code = status
        result._content = json.dumps(payload).encode()
        return result

    def get(url, **_kwargs):
        try:
            if url.endswith("/presence"):
                payload = provisioner_module.sandbox_presence(sid).model_dump()
            elif url.endswith("/api/sandboxes"):
                payload = provisioner_module.list_sandboxes()
            else:
                payload = provisioner_module.get_sandbox(sid).model_dump()
            return response(200, payload)
        except provisioner_module.HTTPException as exc:
            return response(exc.status_code, {"detail": exc.detail})

    def post(_url, *, json, **_kwargs):
        try:
            result = provisioner_module.create_sandbox(provisioner_module.CreateSandboxRequest(**json))
            return response(200, result.model_dump())
        except provisioner_module.HTTPException as exc:
            return response(exc.status_code, {"detail": exc.detail})

    def delete(url, **kwargs):
        try:
            if url.endswith("/recovery"):
                return response(200, provisioner_module.destroy_sandbox_generation(sid, **kwargs["params"]))
            return response(200, provisioner_module.destroy_sandbox(sid))
        except provisioner_module.HTTPException as exc:
            return response(exc.status_code, {"detail": exc.detail})

    monkeypatch.setattr(core, "read_namespaced_pod", read_pod)
    monkeypatch.setattr(core, "read_namespaced_service", read_service)
    monkeypatch.setattr(core, "delete_namespaced_service", delete_service)
    monkeypatch.setattr(core, "delete_namespaced_pod", delete_pod)
    monkeypatch.setattr(core, "list_namespaced_service", lambda *_args, **_kwargs: SimpleNamespace(items=[_node_port_service(item) for item in core.service_sandboxes]))
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "delete", delete)
    try:
        await asyncio.to_thread(provider.release, sid)
        assert sid not in core.service_sandboxes
        assert sid in core.pod_shell_capacities
        assert provider._quarantine.contains(old_info)
        await asyncio.to_thread(provider._reconcile_orphans)

        if async_acquire:
            acquired = await provider.acquire_async("thread-a", user_id="user-a")
        else:
            acquired = await asyncio.to_thread(provider.acquire, "thread-a", user_id="user-a")

        assert acquired == sid
        assert len(deleted_under_fence) == 2
        assert deleted_under_fence == [(provider._owner_id, True)] * 2
        assert sid in core.service_sandboxes
        assert provider._sandbox_infos[sid].container_id != old_info.container_id
        assert not provider._quarantine.contains(old_info)
    finally:
        provider.reset()
        provider._ownership.close()


class _RecordingCoreV1:
    def __init__(
        self,
        *,
        event_loop_thread_id: int,
        ready_after_service_reads: dict[str, int] | None = None,
        service_read_failures: dict[str, list[int]] | None = None,
    ) -> None:
        self.event_loop_thread_id = event_loop_thread_id
        self.thread_ids: list[int] = []
        self.service_sandboxes: set[str] = {"sandbox-existing"}
        self.pod_shell_capacities: dict[str, int] = {
            "sandbox-existing": 10,
            "sandbox-listed": 10,
        }
        self.ready_after_service_reads = ready_after_service_reads or {}
        self.service_read_failures = service_read_failures or {}
        self.service_read_counts: dict[str, int] = {}
        self.services: dict[str, object] = {}
        self.created_pods: list[str] = []
        self.created_pod_specs: dict[str, object] = {}
        self.created_services: list[str] = []
        self.patched_pods: list[str] = []
        self.pod_resource_versions: dict[str, int] = {}
        self.pod_uids: dict[str, str] = {}
        self.pod_annotations: dict[str, dict[str, str]] = {}
        self.terminating_pods: set[str] = set()
        self.events: list[tuple[str, str]] = []
        self.deleted_pods: list[str] = []
        self.listed_pods: list = []

    def _pod_uid(self, sandbox_id: str) -> str:
        if sandbox_id not in self.pod_uids:
            self.pod_uids[sandbox_id] = f"pod-{sandbox_id}-{len(self.created_pods)}"
        return self.pod_uids[sandbox_id]

    def _record_k8s_call(self) -> None:
        thread_id = threading.get_ident()
        self.thread_ids.append(thread_id)
        time.sleep(0)
        if thread_id == self.event_loop_thread_id:
            raise AssertionError("Kubernetes client call ran on the ASGI event-loop thread")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        raise AssertionError("Kubernetes client call ran inside an asyncio event loop")

    def read_namespaced_service(self, _name: str, _namespace: str):
        self._record_k8s_call()
        sandbox_id = _sandbox_id_from_service_name(_name)
        self.service_read_counts[sandbox_id] = self.service_read_counts.get(sandbox_id, 0) + 1
        failures = self.service_read_failures.get(sandbox_id) or []
        if failures:
            raise ApiException(status=failures.pop(0))
        ready_after_reads = self.ready_after_service_reads.get(sandbox_id, 1)
        if sandbox_id not in self.service_sandboxes or self.service_read_counts[sandbox_id] < ready_after_reads:
            raise ApiException(status=404)
        return deepcopy(self.services.setdefault(sandbox_id, _node_port_service(sandbox_id)))

    def read_namespaced_pod(self, _name: str, _namespace: str):
        self._record_k8s_call()
        sandbox_id = _name[len("sandbox-") :]
        capacity = self.pod_shell_capacities.get(sandbox_id)
        if capacity is None:
            raise ApiException(status=404)
        return SimpleNamespace(
            metadata=SimpleNamespace(
                uid=self._pod_uid(sandbox_id),
                labels={"sandbox-id": sandbox_id},
                resource_version=str(self.pod_resource_versions.get(sandbox_id, 0)),
                annotations=dict(self.pod_annotations.get(sandbox_id, {})),
                deletion_timestamp=datetime.now(UTC) if sandbox_id in self.terminating_pods else None,
            ),
            status=SimpleNamespace(phase="Running", conditions=[SimpleNamespace(type="Ready", status="True")], container_statuses=[SimpleNamespace(name="sandbox", ready=True)]),
            spec=self.created_pod_specs[sandbox_id].spec
            if sandbox_id in self.created_pod_specs
            else SimpleNamespace(
                containers=[
                    SimpleNamespace(
                        name="sandbox",
                        env=[SimpleNamespace(name="MAX_SHELL_SESSIONS", value=str(capacity))],
                    )
                ]
            ),
        )

    def create_namespaced_pod(self, _namespace: str, pod):
        self._record_k8s_call()
        sandbox_id = pod.metadata.labels["sandbox-id"]
        self.created_pods.append(sandbox_id)
        self.created_pod_specs[sandbox_id] = pod
        self.pod_resource_versions[sandbox_id] = self.pod_resource_versions.get(sandbox_id, 0) + 1
        env = {item.name: item.value for item in (pod.spec.containers[0].env or [])}
        self.pod_shell_capacities[sandbox_id] = int(env.get("MAX_SHELL_SESSIONS", "10"))
        return SimpleNamespace(metadata=SimpleNamespace(uid=self._pod_uid(sandbox_id)))

    def patch_namespaced_pod(self, name: str, _namespace: str, body):
        self._record_k8s_call()
        sandbox_id = name[len("sandbox-") :]
        metadata = (body or {}).get("metadata") or {}
        expected_uid = metadata.get("uid")
        if expected_uid is not None and expected_uid != self._pod_uid(sandbox_id):
            # The strategic merge patch carries the immutable UID. The API
            # server rejects a patch that addresses a same-name replacement
            # before applying any field in it.
            raise ApiException(status=422)
        annotations = metadata.get("annotations") or {}
        self.pod_annotations.setdefault(sandbox_id, {}).update(annotations)
        self.patched_pods.append(sandbox_id)
        self.events.append(("patch", sandbox_id))
        self.pod_resource_versions[sandbox_id] = self.pod_resource_versions.get(sandbox_id, 0) + 1
        # Kubernetes accepts metadata patches on a Pod that is already
        # terminating; model the returned object rather than hiding it.
        return SimpleNamespace(
            metadata=SimpleNamespace(
                uid=self._pod_uid(sandbox_id),
                resource_version=str(self.pod_resource_versions[sandbox_id]),
                annotations=dict(self.pod_annotations[sandbox_id]),
                deletion_timestamp=datetime.now(UTC) if sandbox_id in self.terminating_pods else None,
            )
        )

    def create_namespaced_service(self, _namespace: str, service) -> None:
        self._record_k8s_call()
        sandbox_id = service.metadata.labels["sandbox-id"]
        self.created_services.append(sandbox_id)
        self.service_sandboxes.add(sandbox_id)
        stored = deepcopy(service)
        stored.metadata.uid = f"service-{sandbox_id}"
        stored.metadata.resource_version = "1"
        stored.spec.ports[0].node_port = 32123
        self.services[sandbox_id] = stored

    def delete_namespaced_service(self, _name: str, _namespace: str, body=None) -> None:
        self._record_k8s_call()
        self.service_sandboxes.discard(_sandbox_id_from_service_name(_name))

    def delete_namespaced_pod(self, _name: str, _namespace: str, body=None) -> None:
        self._record_k8s_call()
        sandbox_id = _name[len("sandbox-") :]
        preconditions = getattr(body, "preconditions", None)
        if preconditions is not None:
            if preconditions.uid is not None and preconditions.uid != self._pod_uid(sandbox_id):
                raise ApiException(status=409)
            if preconditions.resource_version is not None and preconditions.resource_version != str(self.pod_resource_versions.get(sandbox_id, 0)):
                raise ApiException(status=409)
        self.deleted_pods.append(sandbox_id)
        self.pod_shell_capacities.pop(sandbox_id, None)

    def list_namespaced_pod(self, _namespace: str, *, label_selector: str):
        self._record_k8s_call()
        assert label_selector == "app=deer-flow-sandbox"
        return SimpleNamespace(items=list(self.listed_pods))

    def list_namespaced_service(self, _namespace: str, *, label_selector: str):
        self._record_k8s_call()
        assert label_selector == "app=deer-flow-sandbox"
        return SimpleNamespace(items=[_node_port_service("sandbox-listed")])


def _node_port_service(sandbox_id: str):
    return SimpleNamespace(
        metadata=SimpleNamespace(uid=f"service-{sandbox_id}", resource_version="1", labels={"app": "deer-flow-sandbox", "sandbox-id": sandbox_id}, annotations={}, deletion_timestamp=None),
        spec=SimpleNamespace(selector={"sandbox-id": sandbox_id}, ports=[SimpleNamespace(name="http", port=8080, node_port=32123)]),
    )


def _sandbox_id_from_service_name(name: str) -> str:
    assert name.startswith("sandbox-")
    assert name.endswith("-svc")
    return name[len("sandbox-") : -len("-svc")]


@contextmanager
def _detect_provisioner_blocking_io(provisioner_module):
    detector = BlockBuster(scanned_modules=[provisioner_module.__name__])
    detector.activate()
    try:
        yield
    finally:
        detector.deactivate()


def test_sandbox_business_route_handlers_are_sync(provisioner_module) -> None:
    """FastAPI runs sync handlers in its worker pool, away from the event loop."""
    for handler in (
        provisioner_module.create_sandbox,
        provisioner_module.destroy_sandbox,
        provisioner_module.get_sandbox,
        provisioner_module.sandbox_presence,
        provisioner_module.list_sandboxes,
    ):
        assert not inspect.iscoroutinefunction(handler)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "json_body", "expected_created_sandbox"),
    [
        ("POST", "/api/sandboxes", {"sandbox_id": "sandbox-existing", "thread_id": "thread-1", "user_id": "user-1"}, None),
        ("POST", "/api/sandboxes", {"sandbox_id": "sandbox-new", "thread_id": "thread-1", "user_id": "user-1"}, "sandbox-new"),
        ("DELETE", "/api/sandboxes/sandbox-existing", None, None),
        ("GET", "/api/sandboxes/sandbox-existing", None, None),
        ("GET", "/api/sandboxes/sandbox-existing/presence", None, None),
        ("GET", "/api/sandboxes", None, None),
    ],
    ids=["create-existing", "create-new", "destroy", "get", "presence", "list"],
)
async def test_sandbox_business_routes_run_k8s_client_off_event_loop_thread(
    method: str,
    path: str,
    json_body: dict[str, str] | None,
    expected_created_sandbox: str | None,
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    fake_core_v1 = _RecordingCoreV1(
        event_loop_thread_id=threading.get_ident(),
        ready_after_service_reads={"sandbox-new": 2},
    )
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "test-secret")

    with _detect_provisioner_blocking_io(provisioner_module):
        transport = httpx.ASGITransport(app=provisioner_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            headers = {"X-API-Key": "test-secret"}
            if json_body is None:
                response = await client.request(method, path, headers=headers)
            else:
                response = await client.request(method, path, json=json_body, headers=headers)

    assert response.status_code == 200
    assert fake_core_v1.thread_ids
    if expected_created_sandbox is not None:
        assert fake_core_v1.created_pods == [expected_created_sandbox]
        assert fake_core_v1.created_services == [expected_created_sandbox]


@pytest.mark.parametrize(
    ("include_legacy_skills", "expected_mount_names"),
    [
        (
            False,
            ["skills-public", "skills-custom", "skills-legacy", "user-data"],
        ),
        (
            True,
            ["skills-public", "skills-custom", "skills-legacy", "user-data"],
        ),
    ],
    ids=["without-legacy", "with-legacy"],
)
def test_create_sandbox_route_builds_expected_skills_mount_layout(
    include_legacy_skills: bool,
    expected_mount_names: list[str],
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    fake_core_v1 = _RecordingCoreV1(
        event_loop_thread_id=-1,
        ready_after_service_reads={"sandbox-layout": 1},
    )
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)

    response = provisioner_module.create_sandbox(
        provisioner_module.CreateSandboxRequest(
            sandbox_id="sandbox-layout",
            thread_id="thread-1",
            user_id="user-1",
            include_legacy_skills=include_legacy_skills,
        )
    )

    assert response.status == "Running"
    pod = fake_core_v1.created_pod_specs["sandbox-layout"]
    volume_names = [volume.name for volume in pod.spec.volumes]
    mount_names = [mount.name for mount in pod.spec.containers[0].volume_mounts]
    assert volume_names == expected_mount_names
    assert mount_names == expected_mount_names


def test_create_sandbox_route_threads_custom_skills_root_into_pod(
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    fake_core_v1 = _RecordingCoreV1(
        event_loop_thread_id=-1,
        ready_after_service_reads={"sandbox-custom-skills": 1},
    )
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)
    categories = ("public", "custom", "legacy", "integrations")

    response = provisioner_module.create_sandbox(
        provisioner_module.CreateSandboxRequest(
            sandbox_id="sandbox-custom-skills",
            thread_id="thread-1",
            user_id="alice",
            skills_container_path="/custom-skills",
            extra_mounts=[
                provisioner_module.ExtraMount(
                    host_path=(f"/.deer-flow/users/alice/threads/thread-1/skills_view/{category}"),
                    container_path=f"/custom-skills/{category}",
                    read_only=True,
                )
                for category in categories
            ],
        )
    )

    assert response.status == "Running"
    pod = fake_core_v1.created_pod_specs["sandbox-custom-skills"]
    mount_paths = {mount.mount_path for mount in pod.spec.containers[0].volume_mounts}
    assert not any(path.startswith("/mnt/skills") for path in mount_paths)
    assert {f"/custom-skills/{category}" for category in categories} <= mount_paths


@pytest.mark.parametrize(("existing", "next_error"), [(True, 404), (True, 503), (False, 503)], ids=["service-disappears", "repeat-transient", "new-transient"])
def test_create_uses_first_usable_service_snapshot(monkeypatch, provisioner_kubernetes, existing, next_error):
    """Losing a successful Service read must not turn into a missing Pod or a failed create."""
    state = provisioner_kubernetes
    mod = state.module
    monkeypatch.setattr(mod, "SANDBOX_SERVICE_TYPE", "NodePort")
    sid = "snapshot"
    root = f"/api/v1/namespaces/{mod.K8S_NAMESPACE}"
    service_path = f"{root}/services/{mod._svc_name(sid)}"
    pod_path = f"{root}/pods/{mod._pod_name(sid)}"
    pod = state.api_client.sanitize_for_serialization(mod._build_pod(sid, sid))
    pod["metadata"]["uid"] = "pod-a"
    pod["status"] = {"phase": "Running"}
    service = state.api_client.sanitize_for_serialization(mod._build_service(sid, pod_uid="pod-a"))
    service["spec"]["ports"][0]["nodePort"] = 31001
    state.service = service if existing else None
    state.served = False

    def dispatch(method, path, body):
        if method == "GET" and path == service_path:
            if state.served:
                return next_error, {"kind": "Status"}
            if not state.service:
                return 404, {"kind": "Status"}
            state.served = True
            return 200, state.service
        if method == "GET" and path == pod_path:
            return 200, pod
        if method == "PATCH" and path == pod_path:
            assert body["metadata"]["uid"] == "pod-a"
            return 200, pod
        if method == "GET" and path in (f"{root}/pods", f"{root}/services"):
            return 200, {"items": []}
        if method == "POST" and path == f"{root}/pods":
            assert not existing, "a Service error cannot authorize a Pod create"
            return 201, pod
        assert (method, path) == ("POST", f"{root}/services")
        assert not existing, "a repeated create must not replace a lost Service"
        assert body["metadata"]["annotations"]["deer-flow/pod-uid"] == "pod-a"
        state.service = service
        return 201, service

    state.dispatch = dispatch
    response = mod.create_sandbox(mod.CreateSandboxRequest(sandbox_id=sid))
    assert response.status == "Running"
    assert response.sandbox_url == mod._sandbox_url(sid, node_port=31001)
    assert response.service_pod_uid == response.container_id == "pod-a"
    calls = [(method, path) for method, path, _ in state.calls]
    assert calls.count(("GET", service_path)) == (1 if existing else 2)
    assert calls.count(("GET", pod_path)) == 1
    assert [path for method, path in calls if method == "POST"] == ([] if existing else [f"{root}/pods", f"{root}/services"])
    # The very next read encounters the fault, outside the completed create.
    with pytest.raises(ApiException) as error:
        mod.core_v1.read_namespaced_service(mod._svc_name(sid), mod.K8S_NAMESPACE)
    assert error.value.status == next_error


def test_create_sandbox_retries_transient_service_read_errors(monkeypatch: pytest.MonkeyPatch, provisioner_module) -> None:
    fake_core_v1 = _RecordingCoreV1(
        event_loop_thread_id=-1,
        ready_after_service_reads={"sandbox-transient": 3},
        service_read_failures={"sandbox-transient": [503, 429]},
    )
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)
    monkeypatch.setattr(provisioner_module.time, "sleep", lambda _seconds: None)

    response = provisioner_module.create_sandbox(
        provisioner_module.CreateSandboxRequest(
            sandbox_id="sandbox-transient",
            thread_id="thread-1",
            user_id="user-1",
        )
    )

    assert response.status == "Running"
    assert response.sandbox_url == provisioner_module._sandbox_url("sandbox-transient", node_port=32123)
    assert fake_core_v1.service_read_failures["sandbox-transient"] == []
    assert fake_core_v1.service_read_counts["sandbox-transient"] == 3


def test_sandbox_service_defaults_to_node_port_with_node_host_url(provisioner_module) -> None:
    provisioner_module.K8S_NAMESPACE = "mdv-sit"
    provisioner_module.SANDBOX_CONTAINER_PORT = 8080
    provisioner_module.SANDBOX_SERVICE_TYPE = "NodePort"
    provisioner_module.NODE_HOST = "node.example"

    service = provisioner_module._build_service("abc123")

    assert service.spec.type == "NodePort"
    assert service.spec.ports[0].port == 8080
    assert service.spec.ports[0].target_port == 8080
    assert provisioner_module._sandbox_url("abc123", node_port=32123) == "http://node.example:32123"


def test_sandbox_service_supports_cluster_ip_with_dns_url(provisioner_module) -> None:
    provisioner_module.K8S_NAMESPACE = "mdv-sit"
    provisioner_module.SANDBOX_CONTAINER_PORT = 8080
    provisioner_module.SANDBOX_SERVICE_TYPE = "ClusterIP"

    service = provisioner_module._build_service("abc123")

    assert service.spec.type == "ClusterIP"
    assert service.spec.ports[0].port == 8080
    assert service.spec.ports[0].target_port == 8080
    assert provisioner_module._sandbox_url("abc123") == ("http://sandbox-abc123-svc.mdv-sit.svc.cluster.local:8080")


@pytest.mark.asyncio
async def test_auth_middleware(monkeypatch: pytest.MonkeyPatch, provisioner_module) -> None:
    """Verify the X-API-Key middleware: /health is open; /api/* requires a correct key."""
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "test-secret")
    fake_core_v1 = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # /health is always open — no key needed
        r = await client.get("/health")
        assert r.status_code == 200

        # /api/* with no header → 401
        r = await client.get("/api/sandboxes")
        assert r.status_code == 401

        # /api/* with wrong key → 401
        r = await client.get("/api/sandboxes", headers={"X-API-Key": "wrong-key"})
        assert r.status_code == 401

        # /api/* with a non-ASCII key → 401, not a TypeError from compare_digest
        r = await client.get("/api/sandboxes", headers={"X-API-Key": "test-secr\xe9t".encode("latin-1")})
        assert r.status_code == 401

        # /api/* with correct key → not 401 (auth passed; handler runs with the K8s mock)
        r = await client.get("/api/sandboxes", headers={"X-API-Key": "test-secret"})
        assert r.status_code != 401


@pytest.mark.asyncio
async def test_auth_middleware_unset_key(monkeypatch: pytest.MonkeyPatch, provisioner_module) -> None:
    """When PROVISIONER_API_KEY is unset/empty, all /api/* routes return 401."""
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "")
    fake_core_v1 = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # /health is always open even when key is unset
        r = await client.get("/health")
        assert r.status_code == 200

        # /api/* is always 401 when key is unset — even with a header
        r = await client.get("/api/sandboxes")
        assert r.status_code == 401

        r = await client.get("/api/sandboxes", headers={"X-API-Key": "anything"})
        assert r.status_code == 401


PROVISIONER_README = Path(__file__).resolve().parents[2] / "docker" / "provisioner" / "README.md"
README_KEY_ASSIGNMENT = "PROVISIONER_API_KEY=$(docker exec deer-flow-provisioner printenv PROVISIONER_API_KEY)"


def _readme_provisioner_api_requests() -> list[tuple[str, str, dict[str, str], str | None]]:
    """Return (method, path, headers, body) for every README curl that calls the provisioner API."""
    text = PROVISIONER_README.read_text(encoding="utf-8")
    requests_: list[tuple[str, str, dict[str, str], str | None]] = []
    for section in ("### Manual API Testing", "### Verify from Backend Containers"):
        block = text.split(section, 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
        commands = block.replace("\\\n", " ").splitlines()
        uses_key = any("$PROVISIONER_API_KEY" in command for command in commands)
        if uses_key:
            # The commands send the key the provisioner container runs with.
            assert README_KEY_ASSIGNMENT in commands, section
        for command in commands:
            match = re.search(r"docker exec deer-flow-provisioner (curl [^|)]*)", command)
            if not match or "/api/" not in match.group(1):
                continue
            method, headers, body, url = "GET", {}, None, None
            tokens = iter(shlex.split(match.group(1))[1:])
            for token in tokens:
                if token == "-X":
                    method = next(tokens)
                elif token == "-H":
                    name, _, value = next(tokens).partition(": ")
                    headers[name] = value
                elif token == "-d":
                    body = next(tokens)
                elif token.startswith("http://localhost:8002/"):
                    url = token
            assert url is not None, command
            requests_.append((method, url.removeprefix("http://localhost:8002"), headers, body))
    return requests_


@pytest.mark.asyncio
async def test_readme_api_requests_authenticate(monkeypatch: pytest.MonkeyPatch, provisioner_module) -> None:
    """The README's manual requests must pass the key check, which rejects every /api/* request without it."""
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "readme-key")
    monkeypatch.setattr(provisioner_module, "core_v1", _RecordingCoreV1(event_loop_thread_id=-1))
    readme_requests = _readme_provisioner_api_requests()
    assert {(method, path) for method, path, _, _ in readme_requests} == {
        ("POST", "/api/sandboxes"),
        ("GET", "/api/sandboxes/test-001"),
        ("GET", "/api/sandboxes"),
        ("DELETE", "/api/sandboxes/test-001"),
    }

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for method, path, headers, body in readme_requests:
            sent = {name: value.replace("$PROVISIONER_API_KEY", "readme-key") for name, value in headers.items()}
            response = await client.request(method, path, headers=sent, content=body)
            # Past the key check, and a request body the endpoint accepts.
            assert response.status_code not in {401, 422}, (method, path, response.text)


@pytest.mark.skipif(find_script_bash() is None, reason="bash is required to run the README snippet")
@pytest.mark.parametrize(
    ("provisioner_key", "gateway_key", "expected"),
    [("", "", "provisioner key is empty"), ("readme-key", "", "keys differ"), ("readme-key", "other-key", "keys differ"), ("readme-key", "readme-key", "keys match")],
    ids=["provisioner-empty", "gateway-empty", "mismatch", "match"],
)
def test_readme_key_comparison_does_not_print_the_keys(provisioner_key: str, gateway_key: str, expected: str) -> None:
    """Operators paste 401 diagnostics into issues, so the README's check reports only whether the keys match."""
    section = PROVISIONER_README.read_text(encoding="utf-8").split("### Issue: `401 Unauthorized` from `/api/*`", 1)[1]
    block = section.split("```bash\n", 1)[1].split("```", 1)[0]
    # `docker exec <container> printenv PROVISIONER_API_KEY` answers with that container's key.
    stub = 'docker() { case "$2" in deer-flow-provisioner) printf %s "$PROVISIONER_SIDE" ;; deer-flow-gateway) printf %s "$GATEWAY_SIDE" ;; esac; }\n'
    result = subprocess.run(
        [find_script_bash(), "-c", stub + block],
        env={"PATH": os.environ["PATH"], "PROVISIONER_SIDE": provisioner_key, "GATEWAY_SIDE": gateway_key},
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    assert result.stdout.strip() == expected
    for key in filter(None, (provisioner_key, gateway_key)):
        assert key not in result.stdout + result.stderr


@pytest.mark.asyncio
async def test_auth_middleware_strips_configured_key(monkeypatch: pytest.MonkeyPatch, provisioner_module) -> None:
    """A Secret mounted through envFrom keeps its trailing newline; the clean key must still authenticate."""
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "test-secret\r\n")
    fake_core_v1 = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r = await client.get("/api/sandboxes", headers={"X-API-Key": "test-secret"})
        assert r.status_code != 401

        # Stripping must not turn the comparison into a prefix or substring match.
        r = await client.get("/api/sandboxes", headers={"X-API-Key": "test-secret\r\n"})
        assert r.status_code == 401
        r = await client.get("/api/sandboxes", headers={"X-API-Key": "wrong-key"})
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_auth_middleware_whitespace_only_key_stays_unset(monkeypatch: pytest.MonkeyPatch, provisioner_module) -> None:
    """A whitespace-only PROVISIONER_API_KEY reads as unset: every /api/* route stays 401."""
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", " \r\n")
    fake_core_v1 = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r = await client.get("/health")
        assert r.status_code == 200

        r = await client.get("/api/sandboxes")
        assert r.status_code == 401

        r = await client.get("/api/sandboxes", headers={"X-API-Key": "anything"})
        assert r.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_sandbox_id",
    [
        "../../etc",
        "bad_id",
        "UPPER",
        "-leading",
        "trailing-",
        "",
        "a" * 52,
        "abc\ndef",
        "abc\x00def",
    ],
)
async def test_create_sandbox_route_rejects_unsafe_sandbox_id(
    bad_sandbox_id: str,
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    """POST /api/sandboxes rejects traversal and non-DNS-label sandbox_id values before touching K8s."""
    fake_core_v1 = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "test-secret")

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/sandboxes",
            json={"sandbox_id": bad_sandbox_id},
            headers={"X-API-Key": "test-secret"},
        )

    assert response.status_code == 422
    assert not fake_core_v1.created_pods
    assert not fake_core_v1.created_services


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/sandboxes/..%5C..%5Cetc"),
        ("DELETE", "/api/sandboxes/..%5C..%5Cetc"),
        ("DELETE", "/api/sandboxes/..%5C..%5Cetc/recovery?pod_uid=uid-1"),
        ("GET", "/api/sandboxes/..%5C..%5Cetc/presence"),
        ("GET", "/api/sandboxes/bad_id"),
        ("DELETE", "/api/sandboxes/UPPER"),
        ("DELETE", "/api/sandboxes/trailing-/recovery?pod_uid=uid-1"),
        ("GET", f"/api/sandboxes/{'a' * 52}/presence"),
    ],
)
async def test_sandbox_path_routes_reject_unsafe_sandbox_id(
    method: str,
    path: str,
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    """Every path-parameter route fails closed on unsafe sandbox_id values before touching K8s."""
    fake_core_v1 = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "test-secret")

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.request(method, path, headers={"X-API-Key": "test-secret"})

    assert response.status_code == 422
    assert not fake_core_v1.thread_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "valid_sandbox_id",
    [
        "a",
        "a1b2c3d4",
        "0123456789abcdef",
        "550e8400-e29b-41d4-a716-446655440000",
        "a" * 51,
    ],
)
async def test_sandbox_routes_accept_valid_sandbox_ids(
    valid_sandbox_id: str,
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    """Legitimate hex, UUID, and max-length RFC 1123 sandbox_id values work across all routes."""
    fake_core_v1 = _RecordingCoreV1(
        event_loop_thread_id=-1,
        ready_after_service_reads={valid_sandbox_id: 1},
    )
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "test-secret")
    headers = {"X-API-Key": "test-secret"}

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        created = await client.post("/api/sandboxes", json={"sandbox_id": valid_sandbox_id}, headers=headers)
        assert created.status_code == 200
        assert created.json()["sandbox_id"] == valid_sandbox_id
        assert (await client.get(f"/api/sandboxes/{valid_sandbox_id}", headers=headers)).status_code == 200
        assert (await client.get(f"/api/sandboxes/{valid_sandbox_id}/presence", headers=headers)).status_code == 200
        assert (await client.delete(f"/api/sandboxes/{valid_sandbox_id}", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_create_sandbox_route_rejects_backslash_extra_mount_under_posix_base(
    monkeypatch: pytest.MonkeyPatch,
    provisioner_module,
) -> None:
    """POST /api/sandboxes rejects backslash-obfuscated extra_mounts under a POSIX base directory."""
    fake_core_v1 = _RecordingCoreV1(event_loop_thread_id=-1)
    monkeypatch.setattr(provisioner_module, "core_v1", fake_core_v1)
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "test-secret")
    monkeypatch.setattr(provisioner_module, "DEER_FLOW_HOST_BASE_DIR", "/.deer-flow")

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/sandboxes",
            json={
                "sandbox_id": "a1b2c3d4",
                "extra_mounts": [
                    {
                        "host_path": r"/.deer-flow\users\victim",
                        "container_path": "/mnt/integrations/lark-cli/config",
                        "read_only": True,
                    }
                ],
            },
            headers={"X-API-Key": "test-secret"},
        )

    assert response.status_code == 400
    assert not fake_core_v1.created_pods


def test_list_sandboxes_rejects_invalid_sandbox_id_label(monkeypatch: pytest.MonkeyPatch, provisioner_module) -> None:
    """list_sandboxes fails closed with pod_metadata_invalid if a cluster Service carries an unsafe sandbox-id label."""
    bad_service = SimpleNamespace(
        metadata=SimpleNamespace(name="sandbox-bad-svc", labels={"app": "deer-flow-sandbox", "sandbox-id": "../../etc"}),
        spec=SimpleNamespace(ports=[SimpleNamespace(name="http", node_port=31001)]),
    )
    core = MagicMock()
    core.list_namespaced_service.return_value = SimpleNamespace(items=[bad_service])
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.ListingError) as exc_info:
        provisioner_module.list_sandboxes()

    assert exc_info.value.error_code == "pod_metadata_invalid"
    assert exc_info.value.sandbox_id is None
    core.read_namespaced_pod.assert_not_called()
