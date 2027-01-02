"""Regression tests for provisioner lark conflict markers and Terminating handling."""

from __future__ import annotations

import logging
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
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


@pytest.fixture
def sandbox_response_state(monkeypatch, provisioner_kubernetes):
    state = provisioner_kubernetes
    mod = state.module
    monkeypatch.setattr(mod, "SANDBOX_SERVICE_TYPE", "NodePort")
    pod = mod._build_pod("test", "test")
    pod.metadata.uid = "pod-generation"
    pod.status = mod.k8s_client.V1PodStatus(
        phase="Running",
        conditions=[mod.k8s_client.V1PodCondition(type="Ready", status="True")],
        container_statuses=[mod.k8s_client.V1ContainerStatus(name="sandbox", image="sandbox", image_id="sandbox", ready=True, restart_count=0)],
    )
    service = mod._build_service("test", pod_uid=pod.metadata.uid)
    service.metadata.uid = "service-a"
    service.metadata.resource_version = "1"
    service.metadata.annotations["peer/note"] = "keep"
    service.spec.ports[0].node_port = 31001
    state.pod, state.service = pod, service
    state.services_path = f"/api/v1/namespaces/{mod.K8S_NAMESPACE}/services"
    state.service_path = f"{state.services_path}/{service.metadata.name}"
    state.pod_path = f"/api/v1/namespaces/{mod.K8S_NAMESPACE}/pods/{pod.metadata.name}"
    state.errors = {}

    def dispatch(method, path, body):
        assert method == "GET", (method, path, body)
        if path in state.errors:
            return state.errors[path], {"kind": "Status", "message": "injected read failure"}
        if path == state.service_path:
            return 200, state.service
        if path == state.pod_path:
            return 200, state.pod
        assert path == state.services_path
        return 200, {"apiVersion": "v1", "kind": "ServiceList", "items": [state.service]}

    state.dispatch = dispatch
    return state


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
def test_status_attests_pod_readiness_and_service_target(sandbox_response_state, phase, deleting, pod_ready, container_ready, expected):
    state = sandbox_response_state
    model = state.module.k8s_client
    state.pod.status.phase = phase
    state.pod.metadata.deletion_timestamp = datetime(2026, 12, 13, tzinfo=UTC) if deleting else None
    state.pod.status.conditions = [model.V1PodCondition(type="Ready", status=pod_ready)] if pod_ready is not None else []
    sandbox = state.pod.status.container_statuses[0]
    state.pod.status.container_statuses = [model.V1ContainerStatus(name="sidecar", image="sidecar", image_id="sidecar", ready=True, restart_count=0)]
    if container_ready is not None:
        sandbox.ready = container_ready
        state.pod.status.container_statuses.append(sandbox)

    status = state.module.get_sandbox("test")

    assert status.pod_ready is expected
    assert status.service_pod_uid == status.container_id == "pod-generation"
    assert status.status == ("Terminating" if deleting else phase)


@pytest.mark.parametrize("mutation", ["valid", "wrong-selector", "terminating", "legacy", "old-pod", "service-label", "pod-label"])
def test_status_and_list_preserve_service_creation_proof(sandbox_response_state, mutation):
    state = sandbox_response_state
    service = state.service
    if mutation == "wrong-selector":
        service.spec.selector = {"sandbox-id": "other"}
    elif mutation == "terminating":
        service.metadata.deletion_timestamp = datetime(2026, 12, 13, tzinfo=UTC)
    elif mutation == "legacy":
        service.metadata.annotations = None
    elif mutation == "old-pod":
        service.metadata.annotations["deer-flow/pod-uid"] = "old-pod"
    elif mutation == "service-label":
        service.metadata.labels["app"] = "another-controller"
    elif mutation == "pod-label":
        state.pod.metadata.labels["sandbox-id"] = "other"
    snapshot = deepcopy((state.pod, service))
    expected = "pod-generation" if mutation == "valid" else None

    assert state.module.get_sandbox("test").service_pod_uid == expected
    assert state.module.get_sandbox("test").service_pod_uid == expected
    listed = state.module.list_sandboxes()
    assert listed["sandboxes"][0].service_pod_uid == expected
    assert (state.pod, state.service) == snapshot
    assert [(method, path) for method, path, _ in state.calls] == [
        ("GET", state.service_path),
        ("GET", state.pod_path),
        ("GET", state.service_path),
        ("GET", state.pod_path),
        ("GET", state.services_path),
        ("GET", state.pod_path),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/sandboxes/test", "/api/sandboxes"])
async def test_existing_service_after_cluster_domain_change(sandbox_response_state, path):
    state = sandbox_response_state
    mod = state.module
    mod.PROVISIONER_API_KEY = "test-secret"
    mod.SANDBOX_SERVICE_TYPE = "ClusterIP"
    mod.K8S_CLUSTER_DOMAIN = "cluster.local"
    state.service = mod._build_service("test", pod_uid=state.pod.metadata.uid)
    prefix = f"{state.service.metadata.name}.{mod.K8S_NAMESPACE}.svc."
    domain = ("a" * 63 + ".") * 3
    domain += "b" * (253 - len(prefix) - len(domain))

    transport = httpx.ASGITransport(app=mod.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver", headers={"X-API-Key": "test-secret"}) as client:
        assert (await client.get(path)).status_code == 200
        mod.K8S_CLUSTER_DOMAIN = domain + "b"
        response = await client.get(path)
        assert response.status_code == 500
        assert "K8S_CLUSTER_DOMAIN" in response.json()["detail"]
        if path == "/api/sandboxes":
            assert response.json()["error_code"] == "service_without_endpoint"
            assert response.json()["sandbox_id"] == "test"
            assert "sandboxes" not in response.json()
        else:
            state.errors[state.service_path] = 404
            assert (await client.get(path)).status_code == 404
            del state.errors[state.service_path]

        mod.K8S_CLUSTER_DOMAIN = domain
        restored = await client.get(path)
        assert restored.status_code == 200
        item = restored.json()["sandboxes"][0] if path == "/api/sandboxes" else restored.json()
        assert item["sandbox_url"] == f"http://{prefix}{domain}:{mod.SANDBOX_CONTAINER_PORT}"
        assert item["service_pod_uid"] == state.pod.metadata.uid


@pytest.mark.parametrize("resource", ["service", "pod"])
@pytest.mark.parametrize("status", [404, 403, 429, 500])
def test_status_only_maps_missing_resources_to_not_found(sandbox_response_state, resource, status):
    state = sandbox_response_state
    mod = state.module
    path = state.service_path if resource == "service" else state.pod_path
    state.errors[path] = status

    with pytest.raises(mod.HTTPException if status == 404 else mod.ApiException) as error:
        mod.get_sandbox("test")

    assert (error.value.status_code if status == 404 else error.value.status) == status
    assert ("GET", path, None) in state.calls


def test_status_requires_a_usable_service_url(sandbox_response_state):
    state = sandbox_response_state
    state.service.spec.ports[0].node_port = None

    with pytest.raises(state.module.HTTPException) as error:
        state.module.get_sandbox("test")

    assert error.value.status_code == 404
    assert state.calls == [("GET", state.service_path, None)]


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
    assert exc_info.value.error_code == "pod_inspect_failed"
    assert exc_info.value.sandbox_id == "sandbox-2"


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
    assert exc_info.value.error_code == "pod_inspect_failed"
    assert exc_info.value.sandbox_id == "sandbox-2"
    assert "Failed to inspect sandbox sandbox-2: HTTP 503" in caplog.text


def test_list_sandboxes_listing_failure_falls_back_to_status_when_reason_is_missing(monkeypatch, provisioner_module, caplog):
    core = MagicMock()
    core.list_namespaced_service.side_effect = provisioner_module.ApiException(status=403)
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(provisioner_module.HTTPException) as exc_info:
            provisioner_module.list_sandboxes()

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to list services: HTTP 403"
    assert exc_info.value.error_code == "service_list_failed"
    assert exc_info.value.sandbox_id is None
    assert "Failed to list services: HTTP 403" in caplog.text
    assert "Reason: None" not in caplog.text


def test_provisioner_background_api_logs_avoid_none_reason(monkeypatch, provisioner_module, caplog):
    """Best-effort K8s helpers log the status fallback, not ``ApiException``'s None reason."""
    core = MagicMock()
    core.read_namespaced_pod.side_effect = provisioner_module.ApiException(status=503)
    monkeypatch.setattr(provisioner_module, "core_v1", core)
    with caplog.at_level(logging.INFO):
        provisioner_module._pre_adopt_racing_pod("sandbox-1")
    assert "Could not pre-adopt Pod sandbox-sandbox-1: HTTP 503" in caplog.text
    assert "Reason: None" not in caplog.text

    caplog.clear()
    pod = SimpleNamespace(
        metadata=SimpleNamespace(uid="pod-uid", resource_version="7", annotations={}),
    )
    core.read_namespaced_pod.side_effect = None
    core.read_namespaced_pod.return_value = pod
    core.delete_namespaced_pod.side_effect = provisioner_module.ApiException(status=503)
    with caplog.at_level(logging.INFO):
        assert provisioner_module._delete_pod_unless_adopted("sandbox-1") is False
    assert "conditional delete did not run (HTTP 503)" in caplog.text
    assert "Reason: None" not in caplog.text

    caplog.clear()
    core.list_namespaced_service.side_effect = provisioner_module.ApiException(status=503)
    with caplog.at_level(logging.WARNING):
        provisioner_module._sweep_orphaned_pods(exclude_sandbox_id="")
    assert "Could not list sandbox objects for orphan sweep: HTTP 503" in caplog.text
    assert "Reason: None" not in caplog.text


def test_sandbox_presence_falls_back_to_status_when_reason_is_missing(monkeypatch, provisioner_module):
    """Every ``ApiException`` formatter uses the fallback, not just list_sandboxes."""
    core = MagicMock()
    core.read_namespaced_pod.side_effect = provisioner_module.ApiException(status=503)
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as exc_info:
        provisioner_module.sandbox_presence("sandbox-1")

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to check Pod presence: HTTP 503"


def test_existing_capacity_check_falls_back_to_status_when_reason_is_missing(provisioner_kubernetes):
    """The capacity check shares the fallback: a missing reason must not render None."""
    state = provisioner_kubernetes
    mod = state.module
    sid = "sandbox-existing"

    def dispatch(method, path, payload):
        assert method == "GET"
        if path.endswith(f"/services/{mod._svc_name(sid)}"):
            return 200, {"metadata": {"labels": {"sandbox-id": sid}}, "spec": {"ports": [{"name": "http", "port": 8080, "nodePort": 31001}]}}
        assert path.endswith(f"/pods/{mod._pod_name(sid)}")
        return 503, {}

    state.dispatch = dispatch
    with pytest.raises(mod.HTTPException) as exc_info:
        mod.create_sandbox(mod.CreateSandboxRequest(sandbox_id=sid))

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Could not verify existing sandbox shell capacity: HTTP 503"
    root = f"/api/v1/namespaces/{mod.K8S_NAMESPACE}"
    assert state.calls == [
        ("GET", f"{root}/services/{mod._svc_name(sid)}", None),
        ("GET", f"{root}/pods/{mod._pod_name(sid)}", None),
    ]


def test_api_error_reason_passes_through_other_errors(provisioner_module):
    assert provisioner_module._api_error_reason(provisioner_module.ApiException(status=503)) == "HTTP 503"
    assert provisioner_module._api_error_reason(RuntimeError("bad metadata")) == "bad metadata"


def test_list_sandboxes_raises_for_a_service_without_sandbox_id(monkeypatch, provisioner_module):
    core = MagicMock()
    core.list_namespaced_service.return_value = SimpleNamespace(items=[SimpleNamespace(metadata=SimpleNamespace(name="bad-svc", labels={"app": "deer-flow-sandbox"}), spec=SimpleNamespace(ports=[]))])
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as exc_info:
        provisioner_module.list_sandboxes()

    assert exc_info.value.status_code == 500
    assert "bad-svc" in exc_info.value.detail
    assert exc_info.value.error_code == "service_missing_sandbox_id"
    assert exc_info.value.sandbox_id is None


def test_list_sandboxes_raises_for_a_service_without_an_endpoint(monkeypatch, provisioner_module):
    core = MagicMock()
    core.list_namespaced_service.return_value = SimpleNamespace(items=[SimpleNamespace(metadata=SimpleNamespace(labels={"sandbox-id": "sandbox-1"}), spec=SimpleNamespace(ports=[]))])
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    with pytest.raises(provisioner_module.HTTPException) as exc_info:
        provisioner_module.list_sandboxes()

    assert exc_info.value.status_code == 500
    assert "sandbox-1" in exc_info.value.detail
    assert "no usable endpoint" in exc_info.value.detail
    assert exc_info.value.error_code == "service_without_endpoint"
    assert exc_info.value.sandbox_id == "sandbox-1"


@pytest.mark.asyncio
async def test_list_sandboxes_error_fields_reach_the_http_body(monkeypatch, provisioner_module):
    """The Gateway reads only `error_code` and `sandbox_id`; both must be in the JSON body."""
    monkeypatch.setattr(provisioner_module, "PROVISIONER_API_KEY", "test-secret")
    core = MagicMock()
    core.list_namespaced_service.return_value = SimpleNamespace(items=[_service_item("sandbox-1", 31001), _service_item("sandbox-2", 31002)])

    def read_pod(name, namespace):
        if name == provisioner_module._pod_name("sandbox-2"):
            raise provisioner_module.ApiException(status=503, reason="Service Unavailable")
        return _pod(phase="Running")

    core.read_namespaced_pod.side_effect = read_pod
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    transport = httpx.ASGITransport(app=provisioner_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/sandboxes", headers={"X-API-Key": "test-secret"})

    assert response.status_code == 500
    assert response.json() == {
        "detail": "Failed to inspect sandbox sandbox-2: Service Unavailable",
        "error_code": "pod_inspect_failed",
        "sandbox_id": "sandbox-2",
    }


def test_listing_error_codes_are_known_to_the_gateway(provisioner_module):
    """The provisioner image cannot import the harness, so the known-code sets are duplicated."""
    from deerflow.community.aio_sandbox.remote_backend import _PROVISIONER_LISTING_ERROR_CODES

    assert provisioner_module.LISTING_ERROR_CODES == _PROVISIONER_LISTING_ERROR_CODES


def test_sandbox_response_running_pod_without_broker_requirement_still_succeeds(monkeypatch, provisioner_module):
    core = MagicMock()
    core.read_namespaced_pod.return_value = _pod(phase="Running")
    monkeypatch.setattr(provisioner_module, "core_v1", core)

    response = provisioner_module._sandbox_response("sandbox-1", "http://sandbox")

    assert response.status == "Running"
    assert response.sandbox_url == "http://sandbox"
