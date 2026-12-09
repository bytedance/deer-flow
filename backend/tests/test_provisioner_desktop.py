"""Computer Use desktop manifests (`docker/provisioner/desktop.py`) and their Helm twin."""

from __future__ import annotations

import importlib.util
import ipaddress
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DESKTOP_MODULE = REPO_ROOT / "docker" / "provisioner" / "desktop.py"
CHART = REPO_ROOT / "deploy" / "helm" / "deer-flow"

IMAGE = "registry.example.com/desktop:1.0"
TOKEN_SECRET = "desktop-token"
REQUIRED_ENV = {"DESKTOP_IMAGE": IMAGE, "DESKTOP_TOKEN_SECRET": TOKEN_SECRET}


@pytest.fixture()
def desktop():
    spec = importlib.util.spec_from_file_location("provisioner_desktop_test", DESKTOP_MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(spec.name)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        if previous is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous


def _manifests(desktop, **env: str) -> dict[str, dict]:
    settings = desktop.DesktopSettings.from_env({**REQUIRED_ENV, **env})
    documents = desktop.build_desktop_manifests(settings)
    by_name: dict[str, dict] = {}
    for document in documents:
        name = document["metadata"]["name"]
        key = {"NetworkPolicy": name.rsplit("-", 1)[-1]}.get(document["kind"], document["kind"])
        by_name[key] = document
    return by_name


def _pod_spec(documents: dict[str, dict]) -> dict:
    return documents["Deployment"]["spec"]["template"]["spec"]


def _internet_blocks(policy: dict) -> dict[str, list[str]]:
    blocks = [peer["ipBlock"] for rule in policy["spec"]["egress"] for peer in rule["to"] if "ipBlock" in peer and "except" in peer["ipBlock"]]
    return {block["cidr"]: block["except"] for block in blocks}


# --- configuration ---


@pytest.mark.parametrize("missing", ["DESKTOP_IMAGE", "DESKTOP_TOKEN_SECRET"])
def test_image_and_token_are_required(desktop, missing: str) -> None:
    env = {key: value for key, value in REQUIRED_ENV.items() if key != missing}
    with pytest.raises(desktop.DesktopConfigError, match=missing):
        desktop.DesktopSettings.from_env(env)


def test_blank_image_is_not_replaced_by_a_default(desktop) -> None:
    # The only image source is the operator's DESKTOP_IMAGE; an FSL runtime
    # such as cua-spacesd must never become an implicit default.
    with pytest.raises(desktop.DesktopConfigError, match="DESKTOP_IMAGE"):
        desktop.DesktopSettings.from_env({"DESKTOP_TOKEN_SECRET": TOKEN_SECRET, "DESKTOP_IMAGE": "   "})
    with pytest.raises(desktop.DesktopConfigError, match="image is required"):
        desktop.DesktopSettings(image="", token_secret=TOKEN_SECRET)


@pytest.mark.parametrize(
    ("env", "fragment"),
    [
        ({"DESKTOP_RUN_AS_USER": "0"}, "non-root"),
        ({"DESKTOP_RUN_AS_GROUP": "0"}, "non-root"),
        ({"DESKTOP_FS_GROUP": "-1"}, "non-root"),
        ({"DESKTOP_PORT": "70000"}, "port"),
        ({"DESKTOP_PORT": "http"}, "integer"),
        ({"DESKTOP_NAME": "Desktop_1"}, "DNS label"),
        ({"DESKTOP_SERVICE_TYPE": "LoadBalancer"}, "ClusterIP or NodePort"),
        ({"DESKTOP_WRITABLE_PATHS": "/tmp,relative"}, "absolute"),
        ({"DESKTOP_WRITABLE_PATHS": "/tmp/../etc"}, "normalized"),
        ({"DESKTOP_WRITABLE_PATHS": "/"}, "non-root path"),
        ({"DESKTOP_WRITABLE_PATHS": "/tmp,/tmp"}, "twice"),
        ({"DESKTOP_WRITABLE_PATHS": "/dev/shm"}, "memory-backed"),
        ({"DESKTOP_READ_ONLY_ROOT_FILESYSTEM": "maybe"}, "true or false"),
        ({"DESKTOP_MEMORY_REQUEST": "8Gi", "DESKTOP_MEMORY_LIMIT": "4Gi"}, "exceeds"),
        ({"DESKTOP_CPU_LIMIT": "lots"}, "resource quantity"),
        ({"DESKTOP_EGRESS_BLOCKED_CIDRS": "10.0.0.1/8"}, "host bits"),
        ({"DESKTOP_EGRESS_BLOCKED_CIDRS": "0.0.0.0/0"}, "narrower"),
        ({"DESKTOP_EGRESS_BLOCKED_CIDRS": "::ffff:10.0.0.0/104"}, "IPv4-mapped"),
        ({"DESKTOP_INGRESS_CIDRS": "not-a-cidr"}, "CIDR"),
        ({"DESKTOP_DNS_POD_LABELS": ""}, "DNS Pod labels"),
        ({"DESKTOP_GATEWAY_POD_LABELS": ""}, "Gateway"),
        ({"DESKTOP_GATEWAY_POD_LABELS": "", "DESKTOP_GATEWAY_NAMESPACE": "deer-flow", "DESKTOP_INGRESS_CIDRS": "203.0.113.0/24"}, "empty selector"),
        ({"DESKTOP_GATEWAY_POD_LABELS": "app"}, "key=value"),
        ({"DESKTOP_GATEWAY_POD_LABELS": "app=has space"}, "label value"),
        ({"DESKTOP_TOKEN_ENV": "1BAD"}, "environment variable"),
        ({"DESKTOP_IMAGE_PULL_POLICY": "Sometimes"}, "pull policy"),
    ],
)
def test_invalid_settings_fail_before_rendering(desktop, env: dict[str, str], fragment: str) -> None:
    with pytest.raises(desktop.DesktopConfigError, match=fragment):
        desktop.DesktopSettings.from_env({**REQUIRED_ENV, **env})


# --- Pod hardening ---


def test_pod_is_unprivileged_and_isolated_from_the_host(desktop) -> None:
    spec = _pod_spec(_manifests(desktop))
    assert spec["automountServiceAccountToken"] is False
    assert spec["enableServiceLinks"] is False
    assert spec["hostNetwork"] is False and spec["hostPID"] is False and spec["hostIPC"] is False
    assert spec["securityContext"] == {
        "fsGroup": 1000,
        "runAsGroup": 1000,
        "runAsNonRoot": True,
        "runAsUser": 1000,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    (container,) = spec["containers"]
    assert container["image"] == IMAGE
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "privileged": False,
        "readOnlyRootFilesystem": True,
        "runAsGroup": 1000,
        "runAsNonRoot": True,
        "runAsUser": 1000,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert set(container["resources"]["requests"]) == set(container["resources"]["limits"]) == {"cpu", "memory", "ephemeral-storage"}
    assert all("hostPath" not in volume for volume in spec["volumes"])
    assert "initContainers" not in spec


def test_every_writable_path_is_an_empty_dir_on_a_read_only_root(desktop) -> None:
    spec = _pod_spec(_manifests(desktop, DESKTOP_WRITABLE_PATHS="/tmp,/home/desktop", DESKTOP_WRITABLE_SIZE_LIMIT="2Gi"))
    (container,) = spec["containers"]
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    mounts = {mount["mountPath"]: volumes[mount["name"]] for mount in container["volumeMounts"]}
    assert set(mounts) == {"/tmp", "/home/desktop", "/dev/shm"}
    assert mounts["/tmp"]["emptyDir"] == {"sizeLimit": "2Gi"}
    assert mounts["/home/desktop"]["emptyDir"] == {"sizeLimit": "2Gi"}
    assert mounts["/dev/shm"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "1Gi"}
    assert container["securityContext"]["readOnlyRootFilesystem"] is True


def test_read_only_root_can_be_relaxed_for_images_that_need_it(desktop) -> None:
    (container,) = _pod_spec(_manifests(desktop, DESKTOP_READ_ONLY_ROOT_FILESYSTEM="false"))["containers"]
    assert container["securityContext"]["readOnlyRootFilesystem"] is False
    assert container["securityContext"]["allowPrivilegeEscalation"] is False


def test_token_comes_from_the_operator_secret_only(desktop) -> None:
    (container,) = _pod_spec(_manifests(desktop, DESKTOP_TOKEN_SECRET_KEY="token", DESKTOP_TOKEN_ENV="DESKTOP_TOKEN"))["containers"]
    assert container["env"] == [{"name": "DESKTOP_TOKEN", "valueFrom": {"secretKeyRef": {"key": "token", "name": TOKEN_SECRET}}}]


def test_desktop_pods_stay_out_of_the_sandbox_orphan_sweep(desktop, provisioner_module) -> None:
    documents = _manifests(desktop)
    labels = documents["Deployment"]["spec"]["template"]["metadata"]["labels"]
    # _sweep_orphaned_pods lists Pods by app=deer-flow-sandbox and deletes the
    # ones no sandbox Service addresses.
    assert labels.get("app") != provisioner_module._build_pod("s1", "t1").metadata.labels["app"]
    assert documents["Deployment"]["spec"]["replicas"] == 1
    assert documents["Deployment"]["spec"]["strategy"] == {"type": "Recreate"}
    service = documents["Service"]
    assert service["spec"]["type"] == "ClusterIP"
    assert service["spec"]["selector"] == documents["Deployment"]["spec"]["selector"]["matchLabels"]
    assert service["spec"]["ports"] == [{"name": "mcp", "port": 3211, "protocol": "TCP", "targetPort": "mcp"}]


# --- NetworkPolicies ---


def test_egress_blocks_every_cluster_internal_range(desktop) -> None:
    policy = _manifests(desktop)["egress"]
    assert policy["spec"]["policyTypes"] == ["Egress"]
    blocks = _internet_blocks(policy)
    assert set(blocks) == {"0.0.0.0/0", "::/0"}
    blocked = [ipaddress.ip_network(cidr) for excepts in blocks.values() for cidr in excepts]
    for address in ("10.1.2.3", "172.20.0.1", "192.168.1.1", "100.64.0.10", "169.254.169.254", "127.0.0.1", "fd00:ec2::254", "fe80::1", "::1", "64:ff9b::a9fe:a9fe", "64:ff9b::a00:1", "64:ff9b::c0a8:101"):
        assert any(ipaddress.ip_address(address) in network for network in blocked), address
    # NAT64 of a public IPv4 address stays reachable on IPv6-only clusters.
    for address in ("1.1.1.1", "2606:4700:4700::1111", "64:ff9b::101:101"):
        assert not any(ipaddress.ip_address(address) in network for network in blocked), address


def test_extra_blocked_cidrs_join_their_address_family(desktop) -> None:
    blocks = _internet_blocks(_manifests(desktop, DESKTOP_EGRESS_BLOCKED_CIDRS="203.0.113.0/24, 2001:db8::/32,10.0.0.0/8")["egress"])
    assert blocks["0.0.0.0/0"] == [*desktop.BLOCKED_IPV4_CIDRS, "203.0.113.0/24"]
    assert blocks["::/0"] == [*desktop.BLOCKED_IPV6_CIDRS, "2001:db8::/32"]


def test_dns_is_the_only_internal_destination_and_only_on_port_53(desktop) -> None:
    policy = _manifests(desktop, DESKTOP_DNS_CIDRS="169.254.20.10/32")["egress"]
    dns_rule, internet_rule = policy["spec"]["egress"]
    assert "ports" not in internet_rule
    assert dns_rule["ports"] == [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}]
    assert dns_rule["to"] == [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
        },
        {"ipBlock": {"cidr": "169.254.20.10/32"}},
    ]


def test_ingress_admits_only_the_gateway_on_the_mcp_port(desktop) -> None:
    documents = _manifests(desktop, DESKTOP_PORT="8443", DESKTOP_GATEWAY_NAMESPACE="deer-flow-gw")
    policy = documents["ingress"]
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    assert policy["spec"]["podSelector"] == documents["Deployment"]["spec"]["selector"]
    assert policy["spec"]["ingress"] == [
        {
            "from": [
                {
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "deer-flow-gw"}},
                    "podSelector": {"matchLabels": {"app.kubernetes.io/component": "gateway"}},
                }
            ],
            "ports": [{"port": 8443, "protocol": "TCP"}],
        }
    ]


def test_out_of_cluster_gateway_is_admitted_by_cidr(desktop) -> None:
    documents = _manifests(desktop, DESKTOP_GATEWAY_POD_LABELS="", DESKTOP_INGRESS_CIDRS="192.168.65.0/24", DESKTOP_SERVICE_TYPE="NodePort")
    assert documents["ingress"]["spec"]["ingress"][0]["from"] == [{"ipBlock": {"cidr": "192.168.65.0/24"}}]
    assert documents["Service"]["spec"]["type"] == "NodePort"


# --- CLI ---


def test_cli_renders_applyable_manifests(desktop, monkeypatch, capsys) -> None:
    for name, value in REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("K8S_NAMESPACE", "desktops")
    assert desktop.main([]) == 0
    out, err = capsys.readouterr()
    documents = list(yaml.safe_load_all(out))
    assert [document["kind"] for document in documents] == ["NetworkPolicy", "NetworkPolicy", "Service", "Deployment"]
    assert {document["metadata"]["namespace"] for document in documents} == {"desktops"}
    assert "http://deer-flow-desktop.desktops.svc.cluster.local:3211" in err


def test_cli_reports_missing_image(desktop, monkeypatch, capsys) -> None:
    monkeypatch.delenv("DESKTOP_IMAGE", raising=False)
    monkeypatch.setenv("DESKTOP_TOKEN_SECRET", TOKEN_SECRET)
    assert desktop.main(["--format", "json"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "DESKTOP_IMAGE is required" in err


# --- parity with the Helm chart ---


def _helm_desktop(*settings: str) -> dict[str, dict]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is unavailable")
    command = [helm, "template", "deer-flow", str(CHART), "--show-only", "templates/computer-desktop.yaml"]
    for setting in ("computerUse.desktop.enabled=true", f"computerUse.desktop.image={IMAGE}", f"computerUse.desktop.token.secretName={TOKEN_SECRET}", *settings):
        command.extend(["--set", setting])
    rendered = subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8").stdout
    documents: dict[str, dict] = {}
    for document in yaml.safe_load_all(rendered):
        key = {"NetworkPolicy": document["metadata"]["name"].rsplit("-", 1)[-1]}.get(document["kind"], document["kind"])
        documents[key] = document
    return documents


def test_helm_chart_renders_the_same_desktop(desktop) -> None:
    python = _manifests(desktop, DESKTOP_EGRESS_BLOCKED_CIDRS="203.0.113.0/24,2001:db8::/32", DESKTOP_DNS_CIDRS="169.254.20.10/32")
    helm = _helm_desktop(
        "computerUse.desktop.networkPolicy.extraBlockedCIDRs={203.0.113.0/24,2001:db8::/32}",
        "computerUse.desktop.networkPolicy.dns.cidrs={169.254.20.10/32}",
    )
    assert set(helm) == set(python)

    python_pod, helm_pod = _pod_spec(python), _pod_spec(helm)
    for field in ("automountServiceAccountToken", "enableServiceLinks", "hostNetwork", "hostPID", "hostIPC", "securityContext", "volumes", "terminationGracePeriodSeconds"):
        assert helm_pod[field] == python_pod[field], field
    (python_container,), (helm_container,) = python_pod["containers"], helm_pod["containers"]
    for field in ("image", "imagePullPolicy", "ports", "env", "securityContext", "resources", "volumeMounts", "readinessProbe", "livenessProbe"):
        assert helm_container[field] == python_container[field], field
    assert helm["Deployment"]["spec"]["strategy"] == python["Deployment"]["spec"]["strategy"]
    assert helm["Deployment"]["spec"]["replicas"] == python["Deployment"]["spec"]["replicas"]
    assert helm["Service"]["spec"]["ports"] == python["Service"]["spec"]["ports"]

    assert _internet_blocks(helm["egress"]) == _internet_blocks(python["egress"])
    assert helm["egress"]["spec"]["egress"][0] == python["egress"]["spec"]["egress"][0]
    assert helm["ingress"]["spec"]["ingress"][0]["ports"] == python["ingress"]["spec"]["ingress"][0]["ports"]
    for policy in ("egress", "ingress"):
        assert helm[policy]["spec"]["podSelector"] == helm["Deployment"]["spec"]["selector"]
        assert helm[policy]["spec"]["policyTypes"] == python[policy]["spec"]["policyTypes"]
