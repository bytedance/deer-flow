"""Unprivileged Kubernetes desktop for DeerFlow Computer Use (``remote_cua``).

Renders the manifests for one isolated desktop runtime that the Gateway reaches
through ``computer_use.remote.base_url``:

* a single-replica Deployment whose Pod runs as a non-root user with every
  capability dropped, no privilege escalation, the ``RuntimeDefault`` seccomp
  profile, a read-only root filesystem (``emptyDir`` volumes for the writable
  paths), resource requests and limits, no ServiceAccount token, no host
  namespaces and no hostPath volumes;
* a Service on the desktop's MCP port;
* a mandatory egress NetworkPolicy that admits DNS and the public internet but
  blocks every cluster-internal range (RFC 1918, CGNAT, link-local including
  the cloud metadata address, loopback and their IPv6 equivalents, plus any
  operator-supplied CIDRs such as the cluster Pod and Service ranges);
* an ingress NetworkPolicy that admits only the Gateway on the MCP port.

There is no default image. The desktop image is operator-supplied, and DeerFlow
never ships or defaults to an FSL-1.1-MIT runtime image such as ``cua-spacesd``.

Configuration follows the sandbox Pods in ``app.py``: every value comes from an
environment variable and is validated before anything is rendered. The Helm
chart renders the same objects from ``computerUse.desktop`` values
(``deploy/helm/deer-flow/templates/computer-desktop.yaml``); keep both in step.

Usage, from the provisioner image or a checkout::

    DESKTOP_IMAGE=registry.example.com/desktop:1.0 \\
    DESKTOP_TOKEN_SECRET=deer-flow-desktop-token \\
    python desktop.py | kubectl apply -f -

The desktop Pods never carry the ``app=deer-flow-sandbox`` label: the
provisioner's orphan sweep deletes every Pod with that label that no sandbox
Service addresses.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import posixpath
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import DecimalException, localcontext

import yaml
from kubernetes import client as k8s_client
from kubernetes.utils.quantity import parse_quantity

COMPONENT = "computer-desktop"
DEFAULT_NAME = "deer-flow-desktop"
DEFAULT_NAMESPACE = "deer-flow"
DEFAULT_PORT = 3211
DEFAULT_RUN_AS_ID = 1000
DEFAULT_WRITABLE_PATHS = ("/tmp", "/var/tmp", "/run")
DEFAULT_WRITABLE_SIZE_LIMIT = "1Gi"
DEFAULT_SHM_SIZE_LIMIT = "1Gi"
DEFAULT_TOKEN_KEY = "CUA_ENV_TOKEN"
DEFAULT_TOKEN_ENV = "CUA_ENV_TOKEN"
DEFAULT_GATEWAY_POD_LABELS = "app.kubernetes.io/component=gateway"
DEFAULT_DNS_NAMESPACE = "kube-system"
DEFAULT_DNS_POD_LABELS = "k8s-app=kube-dns"
SHM_PATH = "/dev/shm"
SANDBOX_APP_LABEL = "deer-flow-sandbox"

# Destinations the desktop must never reach, whatever the operator configures.
# Rules in a NetworkPolicy are unioned, so the DNS rule is the only way to an
# address inside these ranges, and only on port 53 to the selected DNS Pods.
BLOCKED_IPV4_CIDRS = (
    "10.0.0.0/8",  # RFC 1918
    "172.16.0.0/12",  # RFC 1918
    "192.168.0.0/16",  # RFC 1918
    "100.64.0.0/10",  # RFC 6598 carrier-grade NAT, used by some CNIs for Pods
    "169.254.0.0/16",  # link-local, including the 169.254.169.254 metadata service
    "127.0.0.0/8",  # loopback
)
BLOCKED_IPV6_CIDRS = (
    "fc00::/7",  # unique local, including AWS IMDS fd00:ec2::254
    "fe80::/10",  # link-local
    "::1/128",  # loopback
    # The IPv4 ranges above under the NAT64 well-known prefix 64:ff9b::/96
    # (RFC 6052). On IPv6-only clusters a NAT64 gateway, such as the AWS NAT
    # gateway, would otherwise translate them back to internal IPv4 addresses.
    "64:ff9b::a00:0/104",  # 10.0.0.0/8
    "64:ff9b::ac10:0/108",  # 172.16.0.0/12
    "64:ff9b::c0a8:0/112",  # 192.168.0.0/16
    "64:ff9b::6440:0/106",  # 100.64.0.0/10
    "64:ff9b::a9fe:0/112",  # 169.254.0.0/16
    "64:ff9b::7f00:0/104",  # 127.0.0.0/8
)

_RESOURCE_QUANTITY = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+|[numkMGTPE]|[KMGTPE]i)?")
_DNS_LABEL = re.compile(r"[a-z]([-a-z0-9]*[a-z0-9])?")
_NAMESPACE = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
_LABEL_NAME = re.compile(r"([A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?)")
_LABEL_PREFIX = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
_LABEL_VALUE = re.compile(r"(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SECRET_KEY = re.compile(r"[-._A-Za-z0-9]+")
# Leaves room for the "-ingress" suffix and the ReplicaSet/Pod hash suffixes.
MAX_NAME_LENGTH = 40


class DesktopConfigError(ValueError):
    """A desktop setting is missing or invalid."""


@dataclass(frozen=True)
class DesktopResources:
    requests: dict[str, str]
    limits: dict[str, str]


@dataclass(frozen=True)
class DesktopSettings:
    """Validated settings for one desktop runtime."""

    image: str
    token_secret: str
    name: str = DEFAULT_NAME
    namespace: str = DEFAULT_NAMESPACE
    port: int = DEFAULT_PORT
    image_pull_policy: str = "IfNotPresent"
    image_pull_secrets: tuple[str, ...] = ()
    run_as_user: int = DEFAULT_RUN_AS_ID
    run_as_group: int = DEFAULT_RUN_AS_ID
    fs_group: int = DEFAULT_RUN_AS_ID
    read_only_root_filesystem: bool = True
    writable_paths: tuple[str, ...] = DEFAULT_WRITABLE_PATHS
    writable_size_limit: str = DEFAULT_WRITABLE_SIZE_LIMIT
    shm_size_limit: str = DEFAULT_SHM_SIZE_LIMIT
    resources: DesktopResources = DesktopResources(
        requests={"cpu": "500m", "memory": "1Gi", "ephemeral-storage": "1Gi"},
        limits={"cpu": "2", "memory": "4Gi", "ephemeral-storage": "4Gi"},
    )
    token_secret_key: str = DEFAULT_TOKEN_KEY
    token_env: str = DEFAULT_TOKEN_ENV
    service_type: str = "ClusterIP"
    gateway_pod_labels: tuple[tuple[str, str], ...] = (("app.kubernetes.io/component", "gateway"),)
    gateway_namespace: str = ""
    ingress_cidrs: tuple[str, ...] = ()
    dns_namespace: str = DEFAULT_DNS_NAMESPACE
    dns_pod_labels: tuple[tuple[str, str], ...] = (("k8s-app", "kube-dns"),)
    dns_cidrs: tuple[str, ...] = ()
    extra_blocked_cidrs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_settings(self)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> DesktopSettings:
        """Read every ``DESKTOP_*`` variable; unset ones keep their defaults."""
        env = os.environ if environ is None else environ

        def get(name: str, default: str = "") -> str:
            return env.get(name, default).strip()

        image = get("DESKTOP_IMAGE")
        if not image:
            raise DesktopConfigError("DESKTOP_IMAGE is required: DeerFlow ships no desktop image. Supply an operator-built desktop runtime image that serves the cua MCP surface (GET /health, POST/DELETE /mcp).")
        token_secret = get("DESKTOP_TOKEN_SECRET")
        if not token_secret:
            raise DesktopConfigError("DESKTOP_TOKEN_SECRET is required: name the Secret that holds the bearer token the Gateway sends as computer_use.remote.token, so the desktop never runs unauthenticated.")
        requests: dict[str, str] = {}
        limits: dict[str, str] = {}
        defaults = cls.__dataclass_fields__["resources"].default
        for resource in ("cpu", "memory", "ephemeral-storage"):
            prefix = "DESKTOP_" + resource.upper().replace("-", "_")
            requests[resource] = get(f"{prefix}_REQUEST", defaults.requests[resource])
            limits[resource] = get(f"{prefix}_LIMIT", defaults.limits[resource])
        return cls(
            image=image,
            token_secret=token_secret,
            name=get("DESKTOP_NAME", DEFAULT_NAME),
            namespace=get("K8S_NAMESPACE", DEFAULT_NAMESPACE),
            port=_parse_int("DESKTOP_PORT", get("DESKTOP_PORT", str(DEFAULT_PORT))),
            image_pull_policy=get("DESKTOP_IMAGE_PULL_POLICY", "IfNotPresent"),
            image_pull_secrets=_split_list(get("DESKTOP_IMAGE_PULL_SECRETS")),
            run_as_user=_parse_int("DESKTOP_RUN_AS_USER", get("DESKTOP_RUN_AS_USER", str(DEFAULT_RUN_AS_ID))),
            run_as_group=_parse_int("DESKTOP_RUN_AS_GROUP", get("DESKTOP_RUN_AS_GROUP", str(DEFAULT_RUN_AS_ID))),
            fs_group=_parse_int("DESKTOP_FS_GROUP", get("DESKTOP_FS_GROUP", str(DEFAULT_RUN_AS_ID))),
            read_only_root_filesystem=_parse_bool("DESKTOP_READ_ONLY_ROOT_FILESYSTEM", get("DESKTOP_READ_ONLY_ROOT_FILESYSTEM", "true")),
            writable_paths=_split_list(get("DESKTOP_WRITABLE_PATHS", ",".join(DEFAULT_WRITABLE_PATHS))),
            writable_size_limit=get("DESKTOP_WRITABLE_SIZE_LIMIT", DEFAULT_WRITABLE_SIZE_LIMIT),
            shm_size_limit=get("DESKTOP_SHM_SIZE_LIMIT", DEFAULT_SHM_SIZE_LIMIT),
            resources=DesktopResources(requests=requests, limits=limits),
            token_secret_key=get("DESKTOP_TOKEN_SECRET_KEY", DEFAULT_TOKEN_KEY),
            token_env=get("DESKTOP_TOKEN_ENV", DEFAULT_TOKEN_ENV),
            service_type=get("DESKTOP_SERVICE_TYPE", "ClusterIP"),
            gateway_pod_labels=_parse_labels("DESKTOP_GATEWAY_POD_LABELS", get("DESKTOP_GATEWAY_POD_LABELS", DEFAULT_GATEWAY_POD_LABELS)),
            gateway_namespace=get("DESKTOP_GATEWAY_NAMESPACE"),
            ingress_cidrs=_split_list(get("DESKTOP_INGRESS_CIDRS")),
            dns_namespace=get("DESKTOP_DNS_NAMESPACE", DEFAULT_DNS_NAMESPACE),
            dns_pod_labels=_parse_labels("DESKTOP_DNS_POD_LABELS", get("DESKTOP_DNS_POD_LABELS", DEFAULT_DNS_POD_LABELS)),
            dns_cidrs=_split_list(get("DESKTOP_DNS_CIDRS")),
            extra_blocked_cidrs=_split_list(get("DESKTOP_EGRESS_BLOCKED_CIDRS")),
        )


# ── Parsing and validation ───────────────────────────────────────────────


def _split_list(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_int(name: str, raw: str) -> int:
    try:
        return int(raw)
    except ValueError as exc:
        raise DesktopConfigError(f"{name}={raw!r} must be an integer") from exc


def _parse_bool(name: str, raw: str) -> bool:
    value = raw.lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise DesktopConfigError(f"{name}={raw!r} must be true or false")


def _parse_labels(name: str, raw: str) -> tuple[tuple[str, str], ...]:
    labels: list[tuple[str, str]] = []
    for item in _split_list(raw):
        key, sep, value = item.partition("=")
        if not sep:
            raise DesktopConfigError(f"{name} entry {item!r} must be key=value")
        labels.append((key.strip(), value.strip()))
    return tuple(labels)


def _validate_label(source: str, key: str, value: str) -> None:
    prefix, slash, label = key.rpartition("/")
    if not label or len(label) > 63 or not _LABEL_NAME.fullmatch(label) or (slash and (len(prefix) > 253 or not _LABEL_PREFIX.fullmatch(prefix))):
        raise DesktopConfigError(f"{source} has an invalid label key {key!r}")
    if len(value) > 63 or not _LABEL_VALUE.fullmatch(value):
        raise DesktopConfigError(f"{source} has an invalid label value {value!r} for {key!r}")


def _validate_quantity(source: str, value: str):
    if not _RESOURCE_QUANTITY.fullmatch(value):
        raise DesktopConfigError(f"{source}={value!r} is not a Kubernetes resource quantity")
    try:
        with localcontext() as context:
            context.prec = max(context.prec, len(value) + 19)
            amount = parse_quantity(value)
    except (DecimalException, ValueError) as exc:
        raise DesktopConfigError(f"{source}={value!r}: {exc}") from exc
    if amount <= 0:
        raise DesktopConfigError(f"{source}={value!r} must be positive")
    return amount


def _network(source: str, cidr: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    try:
        network = ipaddress.ip_network(cidr, strict=True)
    except ValueError as exc:
        raise DesktopConfigError(f"{source} entry {cidr!r} is not a CIDR without host bits: {exc}") from exc
    if network.prefixlen == 0:
        raise DesktopConfigError(f"{source} entry {cidr!r} must be narrower than the whole address space")
    return network


def _validate_settings(settings: DesktopSettings) -> None:
    if not settings.image.strip():
        raise DesktopConfigError("The desktop image is required; DeerFlow ships no default desktop image")
    if any(char.isspace() for char in settings.image):
        raise DesktopConfigError(f"Desktop image {settings.image!r} must not contain whitespace")
    if len(settings.name) > MAX_NAME_LENGTH or not _DNS_LABEL.fullmatch(settings.name):
        raise DesktopConfigError(f"Desktop name {settings.name!r} must be a lowercase DNS label of at most {MAX_NAME_LENGTH} characters")
    for label, namespace in (("namespace", settings.namespace), ("DNS namespace", settings.dns_namespace)):
        if len(namespace) > 63 or not _NAMESPACE.fullmatch(namespace):
            raise DesktopConfigError(f"Desktop {label} {namespace!r} is not a valid Kubernetes namespace")
    if settings.gateway_namespace and (len(settings.gateway_namespace) > 63 or not _NAMESPACE.fullmatch(settings.gateway_namespace)):
        raise DesktopConfigError(f"Gateway namespace {settings.gateway_namespace!r} is not a valid Kubernetes namespace")
    if not 1 <= settings.port <= 65535:
        raise DesktopConfigError(f"Desktop port {settings.port} must be in [1, 65535]")
    if settings.image_pull_policy not in {"Always", "IfNotPresent", "Never"}:
        raise DesktopConfigError(f"Image pull policy {settings.image_pull_policy!r} must be Always, IfNotPresent or Never")
    for secret in settings.image_pull_secrets:
        if len(secret) > 253 or not _NAMESPACE.fullmatch(secret.replace(".", "-")):
            raise DesktopConfigError(f"Image pull secret {secret!r} is not a valid Secret name")
    for field, value in (("run as user", settings.run_as_user), ("run as group", settings.run_as_group), ("fsGroup", settings.fs_group)):
        if value <= 0:
            raise DesktopConfigError(f"Desktop {field} must be a non-zero, non-root id (got {value})")
    if settings.service_type not in {"ClusterIP", "NodePort"}:
        raise DesktopConfigError(f"Desktop Service type {settings.service_type!r} must be ClusterIP or NodePort")

    seen_paths: set[str] = set()
    for path in settings.writable_paths:
        normalized = posixpath.normpath(path)
        if not path.startswith("/") or path.startswith("//") or normalized != path or path == "/":
            raise DesktopConfigError(f"Writable path {path!r} must be an absolute, normalized, non-root path")
        if path == SHM_PATH:
            raise DesktopConfigError(f"Writable path {SHM_PATH} is always mounted as a memory-backed volume; remove it from the list")
        if path in seen_paths:
            raise DesktopConfigError(f"Writable path {path!r} is listed twice")
        seen_paths.add(path)
    _validate_quantity("writable size limit", settings.writable_size_limit)
    _validate_quantity("shm size limit", settings.shm_size_limit)
    for resource in ("cpu", "memory", "ephemeral-storage"):
        request = settings.resources.requests.get(resource)
        limit = settings.resources.limits.get(resource)
        if request is None or limit is None:
            raise DesktopConfigError(f"Desktop resources need both a {resource} request and a {resource} limit")
        if _validate_quantity(f"{resource} request", request) > _validate_quantity(f"{resource} limit", limit):
            raise DesktopConfigError(f"Desktop {resource} request {request!r} exceeds its limit {limit!r}")

    if len(settings.token_secret) > 253 or not _NAMESPACE.fullmatch(settings.token_secret.replace(".", "-")):
        raise DesktopConfigError(f"Token Secret {settings.token_secret!r} is not a valid Secret name")
    if not _SECRET_KEY.fullmatch(settings.token_secret_key):
        raise DesktopConfigError(f"Token Secret key {settings.token_secret_key!r} is not a valid Secret key")
    if not _ENV_NAME.fullmatch(settings.token_env):
        raise DesktopConfigError(f"Token environment variable {settings.token_env!r} is not a valid name")

    for key, value in settings.gateway_pod_labels:
        _validate_label("Gateway Pod labels", key, value)
    for key, value in settings.dns_pod_labels:
        _validate_label("DNS Pod labels", key, value)
    if not settings.dns_pod_labels:
        raise DesktopConfigError("DNS Pod labels must select the cluster DNS Pods; an empty selector would admit every Pod in the DNS namespace")
    if not settings.gateway_pod_labels and not settings.ingress_cidrs:
        raise DesktopConfigError("Ingress needs Gateway Pod labels or ingress CIDRs; otherwise the Gateway cannot reach the desktop")
    if settings.gateway_namespace and not settings.gateway_pod_labels:
        raise DesktopConfigError("A Gateway namespace needs Gateway Pod labels; an empty selector would admit every Pod in that namespace")
    for cidr in settings.ingress_cidrs:
        _network("Ingress CIDRs", cidr)
    for cidr in settings.dns_cidrs:
        _network("DNS CIDRs", cidr)
    for cidr in settings.extra_blocked_cidrs:
        network = _network("Egress blocked CIDRs", cidr)
        # The API server refuses an IPv4-mapped IPv6 range as an exception of
        # ::/0. `kubectl apply` keeps going after one object fails, so the
        # Deployment would start without its egress policy. Block the IPv4
        # range instead; the kernel sends mapped addresses as IPv4 anyway.
        if isinstance(network, ipaddress.IPv6Network) and network.network_address.ipv4_mapped is not None:
            raise DesktopConfigError(f"Egress blocked CIDRs entry {cidr!r} is an IPv4-mapped IPv6 range, which Kubernetes rejects; list the IPv4 range instead")


# ── Manifest builders ────────────────────────────────────────────────────


def selector_labels(settings: DesktopSettings) -> dict[str, str]:
    return {
        "app.kubernetes.io/name": "deer-flow",
        "app.kubernetes.io/instance": settings.name,
        "app.kubernetes.io/component": COMPONENT,
    }


def _labels(settings: DesktopSettings) -> dict[str, str]:
    return {**selector_labels(settings), "app": "deer-flow-desktop"}


def _metadata(settings: DesktopSettings, name: str) -> k8s_client.V1ObjectMeta:
    return k8s_client.V1ObjectMeta(name=name, namespace=settings.namespace, labels=_labels(settings))


def _writable_volume_name(index: int) -> str:
    return f"writable-{index}"


def blocked_egress_cidrs(settings: DesktopSettings) -> tuple[list[str], list[str]]:
    """Return the IPv4 and IPv6 ranges excluded from the internet egress rule."""
    ipv4 = list(BLOCKED_IPV4_CIDRS)
    ipv6 = list(BLOCKED_IPV6_CIDRS)
    for cidr in settings.extra_blocked_cidrs:
        network = _network("Egress blocked CIDRs", cidr)
        target = ipv4 if network.version == 4 else ipv6
        if str(network) not in target:
            target.append(str(network))
    return ipv4, ipv6


def build_desktop_pod_spec(settings: DesktopSettings) -> k8s_client.V1PodSpec:
    """The hardened Pod spec shared by the Deployment template."""
    writable_mounts = [k8s_client.V1VolumeMount(name=_writable_volume_name(index), mount_path=path) for index, path in enumerate(settings.writable_paths)]
    volumes = [k8s_client.V1Volume(name=_writable_volume_name(index), empty_dir=k8s_client.V1EmptyDirVolumeSource(size_limit=settings.writable_size_limit)) for index in range(len(settings.writable_paths))]
    # Browsers and X servers need a shared-memory segment larger than the
    # runtime's 64 MiB default; memory-backed, so it counts against the limit.
    volumes.append(k8s_client.V1Volume(name="dshm", empty_dir=k8s_client.V1EmptyDirVolumeSource(medium="Memory", size_limit=settings.shm_size_limit)))
    probe_action = k8s_client.V1TCPSocketAction(port="mcp")
    container = k8s_client.V1Container(
        name="desktop",
        image=settings.image,
        image_pull_policy=settings.image_pull_policy,
        ports=[k8s_client.V1ContainerPort(name="mcp", container_port=settings.port, protocol="TCP")],
        env=[
            k8s_client.V1EnvVar(
                name=settings.token_env,
                value_from=k8s_client.V1EnvVarSource(
                    secret_key_ref=k8s_client.V1SecretKeySelector(name=settings.token_secret, key=settings.token_secret_key),
                ),
            )
        ],
        resources=k8s_client.V1ResourceRequirements(requests=dict(settings.resources.requests), limits=dict(settings.resources.limits)),
        security_context=k8s_client.V1SecurityContext(
            run_as_non_root=True,
            run_as_user=settings.run_as_user,
            run_as_group=settings.run_as_group,
            privileged=False,
            allow_privilege_escalation=False,
            read_only_root_filesystem=settings.read_only_root_filesystem,
            capabilities=k8s_client.V1Capabilities(drop=["ALL"]),
            seccomp_profile=k8s_client.V1SeccompProfile(type="RuntimeDefault"),
        ),
        readiness_probe=k8s_client.V1Probe(tcp_socket=probe_action, initial_delay_seconds=5, period_seconds=10, timeout_seconds=3, failure_threshold=3),
        liveness_probe=k8s_client.V1Probe(tcp_socket=probe_action, initial_delay_seconds=30, period_seconds=20, timeout_seconds=3, failure_threshold=3),
        volume_mounts=[*writable_mounts, k8s_client.V1VolumeMount(name="dshm", mount_path=SHM_PATH)],
    )
    return k8s_client.V1PodSpec(
        automount_service_account_token=False,
        enable_service_links=False,
        host_network=False,
        host_pid=False,
        host_ipc=False,
        restart_policy="Always",
        termination_grace_period_seconds=10,
        image_pull_secrets=[k8s_client.V1LocalObjectReference(name=name) for name in settings.image_pull_secrets] or None,
        security_context=k8s_client.V1PodSecurityContext(
            run_as_non_root=True,
            run_as_user=settings.run_as_user,
            run_as_group=settings.run_as_group,
            fs_group=settings.fs_group,
            seccomp_profile=k8s_client.V1SeccompProfile(type="RuntimeDefault"),
        ),
        containers=[container],
        volumes=volumes,
    )


def build_deployment(settings: DesktopSettings) -> k8s_client.V1Deployment:
    """One replica: a ``remote_cua`` endpoint serves one conversation at a time."""
    return k8s_client.V1Deployment(
        api_version="apps/v1",
        kind="Deployment",
        metadata=_metadata(settings, settings.name),
        spec=k8s_client.V1DeploymentSpec(
            replicas=1,
            # Recreate keeps a single desktop behind the Service during a rollout.
            strategy=k8s_client.V1DeploymentStrategy(type="Recreate"),
            selector=k8s_client.V1LabelSelector(match_labels=selector_labels(settings)),
            template=k8s_client.V1PodTemplateSpec(
                metadata=k8s_client.V1ObjectMeta(labels=_labels(settings)),
                spec=build_desktop_pod_spec(settings),
            ),
        ),
    )


def build_service(settings: DesktopSettings) -> k8s_client.V1Service:
    return k8s_client.V1Service(
        api_version="v1",
        kind="Service",
        metadata=_metadata(settings, settings.name),
        spec=k8s_client.V1ServiceSpec(
            type=settings.service_type,
            selector=selector_labels(settings),
            ports=[k8s_client.V1ServicePort(name="mcp", port=settings.port, target_port="mcp", protocol="TCP")],
        ),
    )


def build_egress_policy(settings: DesktopSettings) -> k8s_client.V1NetworkPolicy:
    """DNS to the cluster resolver plus the public internet, nothing internal."""
    ipv4_blocked, ipv6_blocked = blocked_egress_cidrs(settings)
    dns_ports = [k8s_client.V1NetworkPolicyPort(protocol=protocol, port=53) for protocol in ("UDP", "TCP")]
    dns_peers = [
        k8s_client.V1NetworkPolicyPeer(
            namespace_selector=k8s_client.V1LabelSelector(match_labels={"kubernetes.io/metadata.name": settings.dns_namespace}),
            pod_selector=k8s_client.V1LabelSelector(match_labels=dict(settings.dns_pod_labels)),
        ),
        *(k8s_client.V1NetworkPolicyPeer(ip_block=k8s_client.V1IPBlock(cidr=cidr)) for cidr in settings.dns_cidrs),
    ]
    return k8s_client.V1NetworkPolicy(
        api_version="networking.k8s.io/v1",
        kind="NetworkPolicy",
        metadata=_metadata(settings, f"{settings.name}-egress"),
        spec=k8s_client.V1NetworkPolicySpec(
            pod_selector=k8s_client.V1LabelSelector(match_labels=selector_labels(settings)),
            policy_types=["Egress"],
            egress=[
                k8s_client.V1NetworkPolicyEgressRule(to=dns_peers, ports=dns_ports),
                k8s_client.V1NetworkPolicyEgressRule(
                    to=[
                        k8s_client.V1NetworkPolicyPeer(ip_block=k8s_client.V1IPBlock(cidr="0.0.0.0/0", _except=ipv4_blocked)),
                        k8s_client.V1NetworkPolicyPeer(ip_block=k8s_client.V1IPBlock(cidr="::/0", _except=ipv6_blocked)),
                    ]
                ),
            ],
        ),
    )


def build_ingress_policy(settings: DesktopSettings) -> k8s_client.V1NetworkPolicy:
    """Only the Gateway, and only on the MCP port."""
    peers: list[k8s_client.V1NetworkPolicyPeer] = []
    if settings.gateway_pod_labels:
        peer = k8s_client.V1NetworkPolicyPeer(pod_selector=k8s_client.V1LabelSelector(match_labels=dict(settings.gateway_pod_labels)))
        if settings.gateway_namespace:
            peer.namespace_selector = k8s_client.V1LabelSelector(match_labels={"kubernetes.io/metadata.name": settings.gateway_namespace})
        peers.append(peer)
    peers.extend(k8s_client.V1NetworkPolicyPeer(ip_block=k8s_client.V1IPBlock(cidr=cidr)) for cidr in settings.ingress_cidrs)
    return k8s_client.V1NetworkPolicy(
        api_version="networking.k8s.io/v1",
        kind="NetworkPolicy",
        metadata=_metadata(settings, f"{settings.name}-ingress"),
        spec=k8s_client.V1NetworkPolicySpec(
            pod_selector=k8s_client.V1LabelSelector(match_labels=selector_labels(settings)),
            policy_types=["Ingress"],
            ingress=[
                k8s_client.V1NetworkPolicyIngressRule(
                    _from=peers,
                    ports=[k8s_client.V1NetworkPolicyPort(protocol="TCP", port=settings.port)],
                )
            ],
        ),
    )


def build_desktop_manifests(settings: DesktopSettings) -> list[dict]:
    """Every object the desktop needs, serialized as the API server expects.

    The NetworkPolicies are part of the template, not an option: without them
    a browser on the desktop could reach cluster-internal services and the
    cloud metadata endpoint.
    """
    api = k8s_client.ApiClient()
    return [
        api.sanitize_for_serialization(obj)
        for obj in (
            build_egress_policy(settings),
            build_ingress_policy(settings),
            build_service(settings),
            build_deployment(settings),
        )
    ]


def remote_base_url(settings: DesktopSettings) -> str:
    """The in-cluster ``computer_use.remote.base_url`` for a ClusterIP Service."""
    return f"http://{settings.name}.{settings.namespace}.svc.cluster.local:{settings.port}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render the unprivileged Computer Use desktop manifests from DESKTOP_* environment variables.",
    )
    parser.add_argument("--format", choices=("yaml", "json"), default="yaml", help="Output format (default: yaml)")
    args = parser.parse_args(argv)
    try:
        settings = DesktopSettings.from_env()
    except DesktopConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    manifests = build_desktop_manifests(settings)
    if args.format == "json":
        json.dump({"apiVersion": "v1", "kind": "List", "items": manifests}, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(yaml.safe_dump_all(manifests, sort_keys=False))
    print(f"# computer_use.remote.base_url: {remote_base_url(settings)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
