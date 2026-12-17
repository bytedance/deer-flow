"""Regression tests for provisioner lark conflict markers and Terminating handling."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _pod(*, phase: str = "Running", deletion_timestamp=None, broker: bool = False) -> SimpleNamespace:
    containers = [SimpleNamespace(name="lark-cli-broker")] if broker else []
    init_containers = [SimpleNamespace(name="lark-cli-shim-init")] if broker else []
    return SimpleNamespace(
        metadata=SimpleNamespace(uid="pod-generation", deletion_timestamp=deletion_timestamp),
        status=SimpleNamespace(phase=phase),
        spec=SimpleNamespace(containers=containers, init_containers=init_containers),
    )


@pytest.mark.parametrize(
    "broker_image, runtime, broker, expected_status",
    [
        ("", False, True, 503),  # broker requested but the image is not configured
        ("broker-image", True, False, 409),  # broker configured but the request says non-broker
    ],
)
def test_lark_provisioning_conflicts_carry_capability_refresh_marker(monkeypatch, provisioner_module, broker_image, runtime, broker, expected_status):
    """Both lark config conflicts tell the Gateway to drop its cached capability."""
    monkeypatch.setattr(provisioner_module, "LARK_CLI_BROKER_IMAGE", broker_image)

    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module._validate_lark_provisioning_request(runtime, broker)

    assert error.value.status_code == expected_status
    assert error.value.headers[provisioner_module.CAPABILITY_REFRESH_HEADER] == "lark-broker"


def test_lark_provisioning_request_without_conflict_passes(monkeypatch, provisioner_module):
    monkeypatch.setattr(provisioner_module, "LARK_CLI_BROKER_IMAGE", "broker-image")
    provisioner_module._validate_lark_provisioning_request(True, True)
    provisioner_module._validate_lark_provisioning_request(False, False)


@pytest.mark.parametrize(
    "requirements",
    [
        {"required_broker": False},
        {"required_broker": True},
        {"required_capacity": 5},
    ],
)
def test_sandbox_response_rejects_terminating_pod_when_create_requirements_present(monkeypatch, provisioner_module, requirements):
    """A create coordination request must not settle on a Terminating Pod."""
    # The Pod must satisfy the requested mode, or the pre-existing mode check
    # fires first; this test pins the Terminating check specifically.
    pod = _pod(deletion_timestamp="2026-10-07T00:00:00Z", broker=requirements.get("required_broker") is True)
    core = MagicMock()
    core.read_namespaced_pod.return_value = pod
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module._sandbox_response("sandbox-1", "http://sandbox", **requirements)

    assert error.value.status_code == 409
    assert "terminating" in error.value.detail


def test_sandbox_response_broker_conflict_carries_capability_refresh_marker(monkeypatch, provisioner_module):
    """A post-build broker-mode 409 must also tell the Gateway to drop its cached
    capability observation, or the change lives out the negative cache TTL."""
    core = MagicMock()
    core.read_namespaced_pod.return_value = _pod(broker=False)
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as error:
        provisioner_module._sandbox_response("sandbox-1", "http://sandbox", required_broker=True)

    assert error.value.status_code == 409
    assert error.value.headers[provisioner_module.CAPABILITY_REFRESH_HEADER] == provisioner_module.CAPABILITY_REFRESH_LARK_BROKER


@pytest.mark.parametrize("broker", [False, True])
def test_sandbox_response_attests_pattern_a_and_b_modes(monkeypatch, provisioner_module, broker):
    """Pod observation attests both real layouts: Pattern A (init image only)
    reads attested non-broker; Pattern B (shim + sidecar) reads broker."""
    if broker:
        pod = _pod(broker=True)
    else:
        # Pattern A: the init container is `lark-cli-init` (not the broker's
        # shim-init), no sidecar, credentials mounted on the sandbox container.
        pod = SimpleNamespace(
            metadata=SimpleNamespace(uid="pod-generation", deletion_timestamp=None),
            status=SimpleNamespace(phase="Running"),
            spec=SimpleNamespace(
                containers=[
                    SimpleNamespace(
                        name="sandbox",
                        volume_mounts=[SimpleNamespace(mount_path=f"{provisioner_module.LARK_CLI_CONFIG_CONTAINER_PATH}/u")],
                    )
                ],
                init_containers=[SimpleNamespace(name="lark-cli-init")],
            ),
        )
    core = MagicMock()
    core.read_namespaced_pod.return_value = pod
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    response = provisioner_module._sandbox_response("sandbox-1", "http://sandbox", required_broker=broker)

    assert response.lark_cli_broker is broker


def test_sandbox_response_reports_terminating_status_without_requirements(monkeypatch, provisioner_module):
    """get/list pass no requirements: the phase is data, not an error."""
    core = MagicMock()
    core.read_namespaced_pod.return_value = _pod(deletion_timestamp="2026-10-07T00:00:00Z")
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    response = provisioner_module._sandbox_response("sandbox-1", "http://sandbox")

    assert response.status == "Terminating"
    assert response.sandbox_url == "http://sandbox"


def test_list_sandboxes_keeps_terminating_entries_visible(monkeypatch, provisioner_module):
    """One Terminating Pod must not fail or empty the whole fleet listing."""
    core = MagicMock()

    def read_pod(name, namespace):
        assert namespace == provisioner_module.K8S_NAMESPACE
        if name == "sandbox-sandbox-terminating":
            return _pod(deletion_timestamp="2026-10-07T00:00:00Z")
        return _pod(phase="Running")

    core.read_namespaced_pod.side_effect = read_pod
    core.list_namespaced_service.return_value = SimpleNamespace(
        items=[
            SimpleNamespace(
                metadata=SimpleNamespace(labels={"sandbox-id": "sandbox-terminating"}),
                spec=SimpleNamespace(ports=[SimpleNamespace(name="http", node_port=31001)]),
            ),
            SimpleNamespace(
                metadata=SimpleNamespace(labels={"sandbox-id": "sandbox-running"}),
                spec=SimpleNamespace(ports=[SimpleNamespace(name="http", node_port=31002)]),
            ),
        ]
    )
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    payload = provisioner_module.list_sandboxes()

    assert payload["count"] == 2
    statuses = {entry.sandbox_id: entry.status for entry in payload["sandboxes"]}
    assert statuses == {"sandbox-terminating": "Terminating", "sandbox-running": "Running"}


def _service_item(sandbox_id: str, node_port: int):
    return SimpleNamespace(
        metadata=SimpleNamespace(labels={"sandbox-id": sandbox_id}),
        spec=SimpleNamespace(ports=[SimpleNamespace(name="http", node_port=node_port)]),
    )


def test_list_sandboxes_skips_confirmed_absent_pods(monkeypatch, provisioner_module):
    """A 404 for the Pod is a confirmed absence, not a listing failure."""
    core = MagicMock()
    core.read_namespaced_pod.side_effect = provisioner_module.ApiException(status=404, reason="Not Found")
    core.list_namespaced_service.return_value = SimpleNamespace(items=[_service_item("gone1", 31001)])
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    payload = provisioner_module.list_sandboxes()

    assert payload == {"sandboxes": [], "count": 0}


def test_list_sandboxes_raises_when_a_pod_cannot_be_read(monkeypatch, provisioner_module):
    """An unreadable Pod must not become a successful empty or partial listing.

    The Gateway reads an empty list as "no sandboxes exist" and drains its
    reconciliation grace timers, so a transient API failure here would be
    worse than an explicit 500. The readable sibling comes first: appending it
    and then skipping the failure would still look like a complete listing.
    """
    core = MagicMock()

    def read_pod(name, namespace):
        assert namespace == provisioner_module.K8S_NAMESPACE
        if name == provisioner_module._pod_name("sandbox-2"):
            raise provisioner_module.ApiException(status=503, reason="Service Unavailable")
        return _pod(phase="Running")

    core.read_namespaced_pod.side_effect = read_pod
    core.list_namespaced_service.return_value = SimpleNamespace(items=[_service_item("sandbox-1", 31001), _service_item("sandbox-2", 31002)])
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as exc_info:
        provisioner_module.list_sandboxes()

    assert exc_info.value.status_code == 500
    assert "sandbox-2" in exc_info.value.detail
    assert "Service Unavailable" in exc_info.value.detail


def test_list_sandboxes_falls_back_to_status_when_reason_is_missing(monkeypatch, provisioner_module, caplog):
    """``ApiException(status=503)`` has ``reason=None``; the detail must stay useful."""
    core = MagicMock()

    def read_pod(name, namespace):
        if name == provisioner_module._pod_name("sandbox-2"):
            raise provisioner_module.ApiException(status=503)
        return _pod(phase="Running")

    core.read_namespaced_pod.side_effect = read_pod
    core.list_namespaced_service.return_value = SimpleNamespace(items=[_service_item("sandbox-1", 31001), _service_item("sandbox-2", 31002)])
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(provisioner_module.HTTPException) as exc_info:
            provisioner_module.list_sandboxes()

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to inspect sandbox sandbox-2: HTTP 503"
    assert "Failed to inspect sandbox sandbox-2: HTTP 503" in caplog.text


def test_list_sandboxes_listing_failure_falls_back_to_status_when_reason_is_missing(monkeypatch, provisioner_module):
    core = MagicMock()
    core.list_namespaced_service.side_effect = provisioner_module.ApiException(status=403)
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as exc_info:
        provisioner_module.list_sandboxes()

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to list services: HTTP 403"


def test_sandbox_presence_falls_back_to_status_when_reason_is_missing(monkeypatch, provisioner_module):
    """Every ``ApiException`` formatter uses the fallback, not just list_sandboxes."""
    core = MagicMock()
    core.read_namespaced_pod.side_effect = provisioner_module.ApiException(status=503)
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as exc_info:
        provisioner_module.sandbox_presence("sandbox-1")

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to check Pod presence: HTTP 503"


def test_list_sandboxes_raises_for_a_service_without_sandbox_id(monkeypatch, provisioner_module):
    core = MagicMock()
    core.list_namespaced_service.return_value = SimpleNamespace(items=[SimpleNamespace(metadata=SimpleNamespace(name="bad-svc", labels={"app": "deer-flow-sandbox"}), spec=SimpleNamespace(ports=[]))])
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as exc_info:
        provisioner_module.list_sandboxes()

    assert exc_info.value.status_code == 500
    assert "bad-svc" in exc_info.value.detail


def test_list_sandboxes_raises_for_a_service_without_an_endpoint(monkeypatch, provisioner_module):
    core = MagicMock()
    core.list_namespaced_service.return_value = SimpleNamespace(items=[SimpleNamespace(metadata=SimpleNamespace(labels={"sandbox-id": "sandbox-1"}), spec=SimpleNamespace(ports=[]))])
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as exc_info:
        provisioner_module.list_sandboxes()

    assert exc_info.value.status_code == 500
    assert "sandbox-1" in exc_info.value.detail
    assert "no usable endpoint" in exc_info.value.detail


def test_sandbox_response_running_pod_without_broker_requirement_still_succeeds(monkeypatch, provisioner_module):
    core = MagicMock()
    core.read_namespaced_pod.return_value = _pod(phase="Running")
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    response = provisioner_module._sandbox_response("sandbox-1", "http://sandbox")

    assert response.status == "Running"
    assert response.sandbox_url == "http://sandbox"
