"""Regression tests for provisioner lark conflict markers and Terminating handling."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _pod(*, phase: str = "Running", deletion_timestamp=None, broker: bool = False) -> SimpleNamespace:
    containers = [SimpleNamespace(name="lark-cli-broker")] if broker else []
    init_containers = [SimpleNamespace(name="lark-cli-shim-init")] if broker else []
    return SimpleNamespace(
        metadata=SimpleNamespace(uid="pod-generation", deletion_timestamp=deletion_timestamp, labels={"sandbox-id": "test"}),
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


@pytest.mark.parametrize(
    "phase, deleting, pod_ready, container_ready, expected",
    [
        ("Running", False, "True", True, True),
        ("Running", False, "False", True, False),
        ("Running", False, "True", False, False),
        ("Running", True, "True", True, False),
        ("Pending", False, "True", True, False),
        ("Running", False, None, True, False),
        ("Running", False, "True", None, False),
    ],
)
def test_status_attests_pod_readiness_and_service_target(monkeypatch, provisioner_module, phase, deleting, pod_ready, container_ready, expected):
    mod = provisioner_module
    pod = _pod(phase=phase, deletion_timestamp="now" if deleting else None)
    pod.status.conditions = [SimpleNamespace(type="Ready", status=pod_ready)] if pod_ready is not None else []
    pod.status.container_statuses = [SimpleNamespace(name="sidecar", ready=True), SimpleNamespace(name="sandbox", ready=container_ready)]
    service = mod._build_service("test", pod_uid=pod.metadata.uid)
    service.spec.ports[0].node_port = 31001
    core = MagicMock()
    core.read_namespaced_pod.return_value = pod
    core.read_namespaced_service.return_value = service
    monkeypatch.setattr(mod, "core_v1", core)

    status = mod.get_sandbox("test")

    assert status.pod_ready is expected
    assert status.service_pod_uid == status.container_id == "pod-generation"
    assert status.status == ("Terminating" if deleting else phase)


@pytest.mark.parametrize("mutation", ["wrong-selector", "terminating", "legacy"])
def test_status_withholds_unverified_service_binding(monkeypatch, provisioner_module, mutation):
    mod = provisioner_module
    service = mod._build_service("test", pod_uid="pod-generation")
    service.spec.ports[0].node_port = 31001
    if mutation == "wrong-selector":
        service.spec.selector = {"sandbox-id": "other"}
    elif mutation == "terminating":
        service.metadata.deletion_timestamp = "now"
    else:
        service.metadata.annotations = None
    core = MagicMock()
    core.read_namespaced_service.return_value = service
    core.read_namespaced_pod.return_value = _pod()
    monkeypatch.setattr(mod, "core_v1", core)
    assert mod.get_sandbox("test").service_pod_uid is None


@pytest.mark.parametrize("binding", [None, "old-pod"])
def test_status_repairs_a_managed_service_binding_without_replacing_resources(service_binding_state, binding):
    state = service_binding_state
    state.service.metadata.annotations = {"peer/note": "keep", **({"deer-flow/pod-uid": binding} if binding else {})}
    state.core.list_namespaced_service.return_value = SimpleNamespace(items=[state.service])
    listed = state.mod.list_sandboxes()
    assert listed["sandboxes"][0].service_pod_uid == binding
    state.core.patch_namespaced_service.assert_not_called()

    first = state.mod.get_sandbox("test")
    assert first.service_pod_uid == first.container_id == "pod-generation"
    assert first.pod_ready is True
    assert state.mod.get_sandbox("test").service_pod_uid == "pod-generation"
    assert state.service.metadata.annotations == {"peer/note": "keep", "deer-flow/pod-uid": "pod-generation"}
    assert state.writes == [{"metadata": {"uid": "service-a", "resourceVersion": "1", "annotations": {"deer-flow/pod-uid": "pod-generation"}}}]
    state.core.patch_namespaced_service.assert_called_once()
    state.core.create_namespaced_pod.assert_not_called()
    state.core.delete_namespaced_pod.assert_not_called()
    state.core.delete_namespaced_service.assert_not_called()


@pytest.fixture
def service_binding_state(monkeypatch, provisioner_module):
    from copy import deepcopy

    mod = provisioner_module
    pod = _pod()
    pod.status.conditions = [SimpleNamespace(type="Ready", status="True")]
    pod.status.container_statuses = [SimpleNamespace(name="sandbox", ready=True)]
    service = mod._build_service("test", pod_uid="old")
    service.metadata.uid = "service-a"
    service.metadata.resource_version = "1"
    service.metadata.annotations["peer/note"] = "keep"
    service.spec.ports[0].node_port = 31001
    core = MagicMock()
    core.read_namespaced_pod.side_effect = lambda *args: deepcopy(pod)
    core.read_namespaced_service.side_effect = lambda *args: deepcopy(service)
    writes = []

    def patch(name, namespace, body):
        assert name == mod._svc_name("test")
        assert namespace == mod.K8S_NAMESPACE
        metadata = body["metadata"]
        if metadata["uid"] != service.metadata.uid or metadata["resourceVersion"] != service.metadata.resource_version:
            raise mod.ApiException(status=409)
        writes.append(deepcopy(body))
        service.metadata.annotations.update(metadata["annotations"])
        service.metadata.resource_version = str(int(service.metadata.resource_version) + 1)
        return deepcopy(service)

    core.patch_namespaced_service.side_effect = patch
    monkeypatch.setattr(mod, "core_v1", core)
    return SimpleNamespace(mod=mod, pod=pod, service=service, core=core, writes=writes)


@pytest.mark.parametrize("race", ["version", "service-replaced", "pod-replaced", "persistent-version"])
def test_status_binding_reconciliation_fences_races_and_bounds_conflicts(service_binding_state, race):
    from copy import deepcopy

    state = service_binding_state
    original_patch = state.core.patch_namespaced_service.side_effect
    attempts = []

    def patch(name, namespace, body):
        attempts.append(deepcopy(body))
        if race == "persistent-version" or len(attempts) == 1:
            if race in {"version", "persistent-version"}:
                state.service.metadata.resource_version = str(int(state.service.metadata.resource_version) + 1)
                raise state.mod.ApiException(status=409)
            state.pod.metadata.uid = "pod-b"
            if race == "service-replaced":
                state.service.metadata.uid = "service-b"
                state.service.metadata.resource_version = "2"
                state.service.metadata.annotations["deer-flow/pod-uid"] = "pod-b"
                raise state.mod.ApiException(status=409)
            state.pod.metadata.uid = "pod-generation"
            result = original_patch(name, namespace, body)
            state.pod.metadata.uid = "pod-b"
            return result
        return original_patch(name, namespace, body)

    state.core.patch_namespaced_service.side_effect = patch
    if race == "version":
        result = state.mod.get_sandbox("test")
        assert result.service_pod_uid == result.container_id == "pod-generation"
        assert [item["metadata"]["resourceVersion"] for item in attempts] == ["1", "2"]
    else:
        with pytest.raises(state.mod.HTTPException) as error:
            state.mod.get_sandbox("test")
        assert error.value.status_code == 409
        if race == "persistent-version":
            assert len(attempts) == 3
            assert state.writes == []
        else:
            assert len(attempts) == 1
            successor = state.mod.get_sandbox("test")
            assert successor.service_pod_uid == successor.container_id == "pod-b"
            if race == "service-replaced":
                assert state.writes == []
            else:
                assert [item["metadata"]["annotations"]["deer-flow/pod-uid"] for item in state.writes] == ["pod-generation", "pod-b"]
    assert state.service.metadata.annotations["peer/note"] == "keep"
    state.core.create_namespaced_pod.assert_not_called()
    state.core.delete_namespaced_pod.assert_not_called()
    state.core.delete_namespaced_service.assert_not_called()


@pytest.mark.parametrize("annotation", ["old", "pod-generation"])
def test_status_does_not_attest_a_pod_outside_the_service_selector(service_binding_state, annotation):
    state = service_binding_state
    state.pod.metadata.labels = {"sandbox-id": "other"}
    state.service.metadata.annotations["deer-flow/pod-uid"] = annotation

    response = state.mod.get_sandbox("test")

    assert response.service_pod_uid != response.container_id
    state.core.patch_namespaced_service.assert_not_called()


@pytest.mark.parametrize("status", [403, 500])
def test_status_reports_unavailable_binding_reconciliation_without_runtime_changes(service_binding_state, status):
    state = service_binding_state
    state.core.patch_namespaced_service.side_effect = state.mod.ApiException(status=status, reason="fixture-secret")

    with pytest.raises(state.mod.HTTPException) as error:
        state.mod.get_sandbox("test")

    assert error.value.status_code == 503
    assert "Service patch permission" in error.value.detail
    assert "fixture-secret" not in error.value.detail
    assert state.writes == []
    state.core.create_namespaced_pod.assert_not_called()
    state.core.delete_namespaced_pod.assert_not_called()
    state.core.delete_namespaced_service.assert_not_called()


def test_status_observes_a_binding_patch_whose_response_was_lost(service_binding_state):
    from urllib3.exceptions import ProtocolError

    state = service_binding_state
    original_patch = state.core.patch_namespaced_service.side_effect

    def lose_response(*args):
        original_patch(*args)
        raise ProtocolError("fixture-secret")

    state.core.patch_namespaced_service.side_effect = lose_response
    with pytest.raises(state.mod.HTTPException) as error:
        state.mod.get_sandbox("test")
    assert error.value.status_code == 503
    assert "fixture-secret" not in error.value.detail

    result = state.mod.get_sandbox("test")
    assert result.service_pod_uid == result.container_id == "pod-generation"
    state.core.patch_namespaced_service.assert_called_once()
    assert len(state.writes) == 1


@pytest.mark.parametrize("status", [404, 403, 500])
def test_status_only_maps_a_missing_pod_to_not_found(monkeypatch, provisioner_module, status):
    mod = provisioner_module
    core = MagicMock()
    core.read_namespaced_service.return_value = mod._build_service("test", pod_uid="old")
    core.read_namespaced_service.return_value.spec.ports[0].node_port = 31001
    core.read_namespaced_pod.side_effect = mod.ApiException(status=status)
    monkeypatch.setattr(mod, "core_v1", core)

    with pytest.raises(mod.HTTPException if status == 404 else mod.ApiException) as err:
        mod.get_sandbox("test")
    assert (err.value.status_code if status == 404 else err.value.status) == status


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


def test_sandbox_response_running_pod_without_broker_requirement_still_succeeds(monkeypatch, provisioner_module):
    core = MagicMock()
    core.read_namespaced_pod.return_value = _pod(phase="Running")
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    response = provisioner_module._sandbox_response("sandbox-1", "http://sandbox")

    assert response.status == "Running"
    assert response.sandbox_url == "http://sandbox"
