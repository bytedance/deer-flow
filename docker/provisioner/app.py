"""DeerFlow Sandbox Provisioner Service.

Dynamically creates and manages per-sandbox Pods in Kubernetes.
Each ``sandbox_id`` gets its own Pod + Service.  The backend accesses sandboxes
through NodePort or Kubernetes service DNS, depending on configuration.

The provisioner connects to the host machine's Kubernetes cluster via a
mounted kubeconfig (``~/.kube/config``) or in-cluster config.  Sandbox Pods
run in K8s and are accessed by the backend via the configured Service mode.

Endpoints:
    POST   /api/sandboxes              — Create a sandbox Pod + Service
    DELETE /api/sandboxes/{sandbox_id} — Destroy a sandbox Pod + Service
    DELETE /api/sandboxes/{sandbox_id}/recovery — Recover a specific Pod generation
    GET    /api/sandboxes/{sandbox_id} — Get sandbox status & URL
    GET    /api/sandboxes/{sandbox_id}/presence — Inspect Pod presence & generation
    GET    /api/sandboxes              — List all sandboxes
    GET    /health                     — Provisioner health check

Architecture (docker-compose-dev):
    ┌────────────┐  HTTP  ┌─────────────┐  K8s API  ┌──────────────┐
    │ remote     │ ─────▸ │ provisioner │ ────────▸ │  host K8s    │
    │ _backend   │        │ :8002       │           │  API server  │
    └────────────┘        └─────────────┘           └──────┬───────┘
                                                           │ creates
                          ┌─────────────┐           ┌──────▼───────┐
                          │   backend   │ ────────▸ │   sandbox    │
                          │             │ direct/DNS│   Pod(s)     │
                          └─────────────┘           └──────────────┘
"""

from __future__ import annotations

import asyncio
import base64
import copy
import ipaddress
import logging
import ntpath
import os
import posixpath
import re
import secrets
import string
import time
from contextlib import asynccontextmanager
from decimal import Decimal, DecimalException, localcontext
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

import urllib3
from fastapi import FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from kubernetes import client as k8s_client
from kubernetes import config as k8s_config
from kubernetes.client.rest import ApiException
from kubernetes.config.config_exception import ConfigException
from kubernetes.utils.quantity import parse_quantity
from pydantic import BaseModel, Field, field_validator

# Suppress only the InsecureRequestWarning from urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

# ── Configuration (all tuneable via environment variables) ───────────────

K8S_NAMESPACE = os.environ.get("K8S_NAMESPACE", "deer-flow")
SANDBOX_IMAGE = os.environ.get(
    "SANDBOX_IMAGE",
    "enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:latest",
)
# Optional "lark-cli init" image (Pattern A). When set, sandbox Pods get an init
# container + shared emptyDir that provisions the lark-cli runtime binary, instead
# of a hostPath/PVC runtime mount fed by a Gateway-side GitHub download. Empty ⇒
# feature off (legacy behavior).
LARK_CLI_INIT_IMAGE = os.environ.get("LARK_CLI_INIT_IMAGE", "")
LARK_CLI_RUNTIME_CONTAINER_PATH = "/mnt/integrations/lark-cli/runtime"
LARK_CLI_RUNTIME_VOLUME_NAME = "lark-cli-runtime"
# Optional "lark-cli broker" image (Pattern B, issue #4338). When set, sandbox
# Pods requesting the broker get an init container that stages a shim + a
# long-running broker sidecar that holds the credentials, instead of mounting the
# plaintext config/locks/data credential dirs into the sandbox container. Empty ⇒
# broker off (Pattern A / legacy behavior). Broker supersedes Pattern A when both
# are set.
LARK_CLI_BROKER_IMAGE = os.environ.get("LARK_CLI_BROKER_IMAGE", "")

# Sandbox Pod environment the Gateway forwards from ``sandbox.environment``.
# Entries whose names the provisioner already sets from dedicated request fields
# are dropped so one Pod never carries two sources for the same setting.
RESERVED_SANDBOX_ENVIRONMENT_KEYS = frozenset({"AIO_BASH_MAX_SESSIONS", "MAX_SHELL_SESSIONS", "DEERFLOW_LARK_BROKER_URL"})
MAX_SANDBOX_ENVIRONMENT_ENTRIES = 32
MAX_SANDBOX_ENVIRONMENT_VALUE_CHARS = 1024
SANDBOX_ENVIRONMENT_KEY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
# Machine-readable marker attached to lark provisioning-config conflict
# responses (409/503) telling the Gateway to drop its cached broker
# capability observation for this endpoint. Keep in sync with
# deerflow.integrations.lark_cli.PROVISIONER_CAPABILITY_REFRESH_HEADER.
CAPABILITY_REFRESH_HEADER = "X-DeerFlow-Capability-Refresh"
# Marker value for lark broker capability changes. Keep in sync with
# deerflow.integrations.lark_cli.PROVISIONER_CAPABILITY_REFRESH_LARK_BROKER.
CAPABILITY_REFRESH_LARK_BROKER = "lark-broker"
# Optional comma-separated lark-cli subcommand denylist forwarded to the broker
# sidecar (issue #4338 hardening). Empty ⇒ no subcommand is blocked. See the
# broker README's "subcommand denylist" section.
LARK_CLI_BROKER_DENY_SUBCOMMANDS = os.environ.get("DEERFLOW_LARK_BROKER_DENY_SUBCOMMANDS", "")
LARK_CLI_CONFIG_CONTAINER_PATH = "/mnt/integrations/lark-cli/config"
LARK_CLI_LOCKS_CONTAINER_PATH = f"{LARK_CLI_CONFIG_CONTAINER_PATH}/locks"
LARK_CLI_DATA_CONTAINER_PATH = "/mnt/integrations/lark-cli/data"
# Where the broker sidecar reads the per-user credentials (sidecar-only paths).
LARK_BROKER_SIDECAR_CONFIG_PATH = "/var/lark/config"
LARK_BROKER_SIDECAR_LOCKS_PATH = f"{LARK_BROKER_SIDECAR_CONFIG_PATH}/locks"
LARK_BROKER_SIDECAR_DATA_PATH = "/var/lark/data"
LARK_BROKER_CONFIG_VOLUME_NAME = "lark-cli-config"
LARK_BROKER_LOCKS_VOLUME_NAME = "lark-cli-locks"
LARK_BROKER_DATA_VOLUME_NAME = "lark-cli-data"
LARK_BROKER_URL = "http://127.0.0.1:8788"
THREADS_HOST_PATH = os.environ.get("THREADS_HOST_PATH", "/.deer-flow/threads")
DEER_FLOW_HOST_BASE_DIR = os.environ.get("DEER_FLOW_HOST_BASE_DIR", "/.deer-flow")
SKILLS_PVC_NAME = os.environ.get("SKILLS_PVC_NAME", "")
USERDATA_PVC_NAME = os.environ.get("USERDATA_PVC_NAME", "")
USERDATA_VOLUME_NAME = "user-data"
_ALLOWED_SKILLS_PVC_SUBPATH_FIELDS = frozenset({"user_id", "thread_id"})


def _validate_skills_pvc_subpath_template(raw: str) -> str:
    """Validate the optional skills-PVC subPath template at startup.

    Only the ``{user_id}`` and ``{thread_id}`` placeholders may be used, and the
    rendered subPath must stay a relative path without ``..`` segments.
    """
    if not raw:
        return raw
    try:
        parsed = list(string.Formatter().parse(raw))
    except ValueError as exc:
        raise RuntimeError(
            f"Invalid SKILLS_PVC_SUBPATH_TEMPLATE={raw!r}; expected only {{user_id}} and {{thread_id}} placeholders: {exc}"
        ) from exc
    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if field_name not in _ALLOWED_SKILLS_PVC_SUBPATH_FIELDS:
            raise RuntimeError(
                f"Invalid SKILLS_PVC_SUBPATH_TEMPLATE={raw!r}; field {field_name!r} is not supported "
                "(expected only {user_id} and {thread_id})"
            )
        if conversion or format_spec:
            raise RuntimeError(
                f"Invalid SKILLS_PVC_SUBPATH_TEMPLATE={raw!r}; field {field_name!r} "
                "must not use a conversion or format spec"
            )
    rendered = raw.format(user_id="user", thread_id="thread")
    if "{" in rendered or "}" in rendered:
        raise RuntimeError(
            f"Invalid SKILLS_PVC_SUBPATH_TEMPLATE={raw!r}; rendered subPath must not contain literal braces"
        )
    if "\\" in rendered or "\x00" in rendered:
        raise RuntimeError(
            f"Invalid SKILLS_PVC_SUBPATH_TEMPLATE={raw!r}; rendered subPath must not contain backslashes or NUL bytes"
        )
    if rendered.startswith("/"):
        raise RuntimeError(
            f"Invalid SKILLS_PVC_SUBPATH_TEMPLATE={raw!r}; rendered subPath must be relative and must not contain a '..' path segment"
        )
    segments = rendered.split("/")
    if ".." in segments:
        raise RuntimeError(
            f"Invalid SKILLS_PVC_SUBPATH_TEMPLATE={raw!r}; rendered subPath must be relative and must not contain a '..' path segment"
        )
    if "" in segments or "." in segments:
        raise RuntimeError(
            f"Invalid SKILLS_PVC_SUBPATH_TEMPLATE={raw!r}; rendered subPath must not contain empty or '.' path segments"
        )
    return raw


SKILLS_PVC_SUBPATH_TEMPLATE = _validate_skills_pvc_subpath_template(os.environ.get("SKILLS_PVC_SUBPATH_TEMPLATE", ""))
SANDBOX_CONTAINER_PORT_RAW = os.environ.get("SANDBOX_CONTAINER_PORT", "8080")
SANDBOX_SERVICE_TYPE = os.environ.get("SANDBOX_SERVICE_TYPE", "NodePort")
try:
    SANDBOX_CONTAINER_PORT = int(SANDBOX_CONTAINER_PORT_RAW)
except ValueError as exc:
    raise RuntimeError(f"Invalid SANDBOX_CONTAINER_PORT={SANDBOX_CONTAINER_PORT_RAW!r}; expected an integer TCP port") from exc
if not (1 <= SANDBOX_CONTAINER_PORT <= 65535):
    raise RuntimeError(f"Invalid SANDBOX_CONTAINER_PORT={SANDBOX_CONTAINER_PORT}; expected a value in [1, 65535]")
if SANDBOX_SERVICE_TYPE not in {"NodePort", "ClusterIP"}:
    raise RuntimeError(f"Invalid SANDBOX_SERVICE_TYPE={SANDBOX_SERVICE_TYPE!r}; expected 'NodePort' or 'ClusterIP'")
# Pod names are ``sandbox-{id}`` and Service DNS labels are
# ``sandbox-{id}-svc`` (max 63 chars, RFC 1123/1035 label) and ``sandbox-id``
# labels must start and end with alphanumeric characters. Limiting sandbox_id
# to 1..51 lowercase alphanumerics/hyphens also satisfies SAFE_THREAD_ID_PATTERN
# when create_sandbox falls back to ``thread_id = req.thread_id or sandbox_id``.
SAFE_SANDBOX_ID_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{0,49}[a-z0-9])?$"
SAFE_THREAD_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
SAFE_USER_ID_PATTERN = r"^[A-Za-z0-9_\-]+$"
_SAFE_SANDBOX_ID_RE = re.compile(r"\A[a-z0-9](?:[a-z0-9-]{0,49}[a-z0-9])?\Z")
_SAFE_THREAD_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
_SAFE_USER_ID_RE = re.compile(r"\A[A-Za-z0-9_\-]+\Z")
DEFAULT_USER_ID = "default"
DEFAULT_SKILLS_CONTAINER_PATH = "/mnt/skills"
DEFAULT_MAX_SHELL_SESSIONS = 10
MAX_EXTRA_MOUNTS = 10
ALLOWED_EXTRA_MOUNT_PATHS = {
    "/mnt/acp-workspace",
    "/mnt/integrations/lark-cli/config",
    "/mnt/integrations/lark-cli/config/locks",
    "/mnt/integrations/lark-cli/data",
    "/mnt/integrations/lark-cli/runtime",
}
MANAGED_SKILL_CATEGORY_NAMES = (
    "public",
    "custom",
    "legacy",
    "integrations",
)
RESERVED_SANDBOX_MOUNT_PATHS = (
    "/mnt/user-data",
    "/mnt/acp-workspace",
    "/mnt/integrations/lark-cli",
)

# Path to the kubeconfig *inside* the provisioner container.
# Typically the host's ~/.kube/config is mounted here.
KUBECONFIG_PATH = os.environ.get("KUBECONFIG_PATH", "/root/.kube/config")
PROVISIONER_API_KEY = os.environ.get("PROVISIONER_API_KEY", "")

# The hostname / IP that the backend uses to reach NodePort services. On Docker
# Desktop for macOS this is ``host.docker.internal``; on Linux it may be the
# host's LAN IP. Ignored when SANDBOX_SERVICE_TYPE=ClusterIP.
NODE_HOST = os.environ.get("NODE_HOST", "host.docker.internal")


# The client's parse_quantity also accepts Decimal spellings (NaN, underscores,
# exponents combined with SI suffixes) that the Kubernetes API rejects.
_RESOURCE_QUANTITY = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+|[numkMGTPE]|[KMGTPE]i)?")


def _read_resource_quantity(name: str, default: str) -> tuple[str, Decimal]:
    value = os.environ.get(name, default)
    if not _RESOURCE_QUANTITY.fullmatch(value):
        raise RuntimeError(f"Invalid {name}={value!r}: expected a Kubernetes resource quantity")
    try:
        with localcontext() as context:
            # Keep comparisons exact even when multiplying by Ei (2**60).
            context.prec = max(context.prec, len(value) + 19)
            amount = parse_quantity(value)
    except (DecimalException, ValueError) as exc:
        raise RuntimeError(f"Invalid {name}={value!r}: {exc}") from exc
    if amount < 0:
        raise RuntimeError(f"Invalid {name}={value!r}: resource quantities must be nonnegative")
    return value, amount


def _load_sandbox_resources() -> k8s_client.V1ResourceRequirements:
    requests = {}
    limits = {}
    for resource, default_request, default_limit in (
        ("cpu", "100m", "1000m"),
        ("memory", "256Mi", "1Gi"),
        ("ephemeral-storage", "500Mi", "500Mi"),
    ):
        prefix = "SANDBOX_" + resource.upper().replace("-", "_")
        requests[resource], request = _read_resource_quantity(f"{prefix}_REQUEST", default_request)
        limits[resource], limit = _read_resource_quantity(f"{prefix}_LIMIT", default_limit)
        if request > limit:
            raise RuntimeError(f"{prefix}_REQUEST={requests[resource]!r} exceeds {prefix}_LIMIT={limits[resource]!r}")
    return k8s_client.V1ResourceRequirements(requests=requests, limits=limits)


def _read_readiness_seconds(name: str, *, minimum: int) -> int:
    raw = os.environ.get(name, "5")
    # Kubernetes Probe timing fields are signed 32-bit integers.
    if not re.fullmatch(r"[0-9]{1,10}", raw) or not minimum <= int(raw) <= 2_147_483_647:
        raise RuntimeError(f"Invalid {name}={raw!r}, expected an integer in [{minimum}, 2147483647]")
    return int(raw)


SANDBOX_READINESS_INITIAL_DELAY_SECONDS = _read_readiness_seconds("SANDBOX_READINESS_INITIAL_DELAY_SECONDS", minimum=0)
SANDBOX_READINESS_PERIOD_SECONDS = _read_readiness_seconds("SANDBOX_READINESS_PERIOD_SECONDS", minimum=1)
SANDBOX_RESOURCES = _load_sandbox_resources()


def join_host_path(base: str, *parts: str) -> str:
    """Join host filesystem path segments for a Kubernetes hostPath.

    Windows-styled bases keep Windows separators; every other base joins
    POSIX-style regardless of the OS running the provisioner — a hostPath in
    a pod spec is always interpreted by the (Linux) kubelet, and joining with
    the native separator here would emit invalid backslash paths when the
    provisioner itself runs on Windows.
    """
    if not parts:
        return base

    if _is_windows_host_path(base):
        result = PureWindowsPath(base)
        for part in parts:
            result /= part
        return str(result)

    result = PurePosixPath(base)
    for part in parts:
        result /= part
    return str(result)


def _is_forward_slash_unc_path(path: str) -> bool:
    """Whether *path* is a forward-slash Windows UNC path (``//server/share...``)."""
    if not path.startswith("//") or path.startswith("///"):
        return False
    parts = path[2:].split("/")
    if len(parts) < 2:
        return False
    server, share = parts[0], parts[1]
    if not server or not share or server in {".", ".."} or share in {".", ".."}:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in (server + share)):
        return False
    return bool(PureWindowsPath(path).drive)


def _is_windows_host_path(path: str) -> bool:
    """Whether *path* is expressed with Windows host-path syntax (drive or UNC)."""
    return bool(re.match(r"^[A-Za-z]:[\\/]", path) or path.startswith("\\\\") or _is_forward_slash_unc_path(path))


def _validate_sandbox_id(sandbox_id: str) -> str:
    """Validate *sandbox_id* for K8s Pod/Service names, labels, and path fallback."""
    if not isinstance(sandbox_id, str) or not _SAFE_SANDBOX_ID_RE.fullmatch(sandbox_id):
        raise HTTPException(status_code=400, detail=f"Invalid sandbox_id: {sandbox_id!r}")
    return sandbox_id


def _validate_thread_id(thread_id: str) -> str:
    """Validate *thread_id* before using it in hostPath or PVC subPath segments."""
    if not isinstance(thread_id, str) or not _SAFE_THREAD_ID_RE.fullmatch(thread_id):
        raise HTTPException(status_code=400, detail=f"Invalid thread_id: {thread_id!r}")
    return thread_id


def _validate_user_id(user_id: str) -> str:
    """Validate *user_id* before using it in hostPath or PVC subPath segments."""
    if not isinstance(user_id, str) or not _SAFE_USER_ID_RE.fullmatch(user_id):
        raise HTTPException(status_code=400, detail=f"Invalid user_id: {user_id!r}")
    return user_id


def _norm_host_path(path: str) -> str:
    """Normalize a host path, keeping POSIX-style paths POSIX on any host OS.

    Kubernetes hostPath values are interpreted by a Linux kubelet, so a
    ``/state/...`` root must not pick up the running OS's separators when the
    provisioner itself happens to run on Windows. Windows-styled paths use
    ``ntpath`` explicitly so their semantics do not flip with the host OS
    either.
    """
    if _is_windows_host_path(path):
        return ntpath.normpath(path)
    return posixpath.normpath(path)


def _is_abs_host_path(path: str) -> bool:
    """Whether *path* is absolute under its own style.

    ``ntpath.isabs`` reports drive-less leading-slash paths like ``/state/x``
    as relative since Python 3.13, so POSIX-styled paths must be judged by
    ``posixpath.isabs`` or a valid extra mount would be rejected on a Windows
    host.
    """
    if _is_windows_host_path(path):
        return ntpath.isabs(path)
    return posixpath.isabs(path)


def _thread_directory_name(thread_id: str) -> str:
    """Mirror deerflow.config.paths for this standalone image."""
    _validate_thread_id(thread_id)
    return thread_id if thread_id == thread_id.lower() else "~" + thread_id.encode("ascii").hex()


def _host_base_dir_for_extra_mounts() -> str:
    """Return the host-visible DeerFlow state root used for controlled mounts."""
    if DEER_FLOW_HOST_BASE_DIR:
        return _norm_host_path(DEER_FLOW_HOST_BASE_DIR)

    normalized_threads = _norm_host_path(THREADS_HOST_PATH)
    segments = ntpath if _is_windows_host_path(normalized_threads) else posixpath
    if segments.basename(normalized_threads) == "threads":
        return segments.dirname(normalized_threads)
    return ""


def _is_path_under_base(path: str, base: str) -> bool:
    """Return whether *path* is inside *base* after normalization."""
    if not path or not base or "\x00" in path or "\x00" in base:
        return False
    base_is_windows = _is_windows_host_path(base)
    if _is_windows_host_path(path) != base_is_windows:
        return False
    if not base_is_windows and ("\\" in path or "\\" in base):
        return False
    if base_is_windows:
        try:
            return PureWindowsPath(ntpath.normpath(path)).is_relative_to(PureWindowsPath(ntpath.normpath(base)))
        except ValueError:
            return False
    try:
        norm_base = posixpath.normpath(base)
        return posixpath.commonpath([posixpath.normpath(path), norm_base]) == norm_base
    except ValueError:
        return False


def _normalize_skills_container_path(container_path: str) -> str:
    """Return a canonical skills root that cannot overlap platform mounts."""
    if not container_path or "\x00" in container_path or "\\" in container_path or not container_path.startswith("/") or container_path.startswith("//"):
        raise HTTPException(status_code=400, detail="The skills container path must be an absolute non-root path")

    normalized = posixpath.normpath(container_path)
    if normalized == "/" or normalized != container_path:
        raise HTTPException(
            status_code=400,
            detail="The skills container path must not be root or contain redundant separators, '.' or '..'",
        )

    root = PurePosixPath(normalized)
    for reserved_path in RESERVED_SANDBOX_MOUNT_PATHS:
        reserved = PurePosixPath(reserved_path)
        if root == reserved or root.is_relative_to(reserved) or reserved.is_relative_to(root):
            raise HTTPException(
                status_code=400,
                detail=f"The skills container path {normalized!r} overlaps reserved sandbox path {reserved_path!r}",
            )
    return normalized


def _managed_skill_category_mount_paths(
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
) -> set[str]:
    root = _normalize_skills_container_path(skills_container_path)
    return {posixpath.join(root, category) for category in MANAGED_SKILL_CATEGORY_NAMES}


def _normalize_extra_mount_container_path(
    container_path: str,
    *,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
) -> str:
    if "\x00" in container_path or "\\" in container_path:
        raise HTTPException(status_code=400, detail=f"Unsupported extra mount path: {container_path}")
    normalized = posixpath.normpath(container_path)
    if not normalized.startswith("/"):
        raise HTTPException(status_code=400, detail=f"Extra mount path must be absolute: {container_path}")
    allowed_paths = ALLOWED_EXTRA_MOUNT_PATHS | _managed_skill_category_mount_paths(
        skills_container_path
    )
    if normalized not in allowed_paths:
        raise HTTPException(status_code=400, detail=f"Unsupported extra mount path: {container_path}")
    return normalized


def _validated_extra_mounts(
    extra_mounts: list["ExtraMount"] | None,
    *,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
) -> list["ExtraMount"]:
    """Validate extra mounts before converting them into K8s hostPath/PVC mounts."""
    if not extra_mounts:
        return []
    if len(extra_mounts) > MAX_EXTRA_MOUNTS:
        raise HTTPException(status_code=400, detail=f"Too many extra mounts; max is {MAX_EXTRA_MOUNTS}")

    host_base_dir = _host_base_dir_for_extra_mounts()
    base_is_windows = _is_windows_host_path(host_base_dir)
    seen_container_paths: set[str] = set()
    validated: list[ExtraMount] = []
    for mount in extra_mounts:
        if "\x00" in mount.host_path:
            raise HTTPException(status_code=400, detail=f"Invalid extra mount host path: {mount.host_path}")
        if not base_is_windows and "\\" in mount.host_path:
            raise HTTPException(status_code=400, detail=f"Extra mount host path is outside DeerFlow state: {mount.host_path}")
        host_path = _norm_host_path(mount.host_path)
        if not _is_abs_host_path(host_path):
            raise HTTPException(status_code=400, detail=f"Extra mount host path must be absolute: {mount.host_path}")
        if not _is_path_under_base(host_path, host_base_dir):
            raise HTTPException(status_code=400, detail=f"Extra mount host path is outside DeerFlow state: {mount.host_path}")

        container_path = _normalize_extra_mount_container_path(
            mount.container_path,
            skills_container_path=skills_container_path,
        )
        if container_path in seen_container_paths:
            raise HTTPException(status_code=400, detail=f"Duplicate extra mount path: {container_path}")
        seen_container_paths.add(container_path)

        validated.append(
            ExtraMount(
                host_path=host_path,
                container_path=container_path,
                read_only=mount.read_only,
            )
        )
    return validated


def _extra_mount_volume_name(index: int) -> str:
    return f"extra-{index}"


def _lark_cli_runtime_enabled(provision_lark_cli_runtime: bool) -> bool:
    """Whether to provision the lark-cli runtime via init container + emptyDir."""
    return bool(LARK_CLI_INIT_IMAGE) and provision_lark_cli_runtime


def _lark_cli_broker_enabled(provision_lark_cli_broker: bool) -> bool:
    """Whether to provision the lark-cli broker sidecar (Pattern B)."""
    return bool(LARK_CLI_BROKER_IMAGE) and provision_lark_cli_broker


def _validate_lark_provisioning_request(runtime: bool, broker: bool) -> None:
    # Both conflicts mean the Gateway's cached capability observation no longer
    # matches this deployment's configuration; the marker tells it to re-probe
    # on the next acquire instead of repeating the failure for the cache TTL.
    conflict_headers = {CAPABILITY_REFRESH_HEADER: CAPABILITY_REFRESH_LARK_BROKER}
    if broker and not LARK_CLI_BROKER_IMAGE:
        raise HTTPException(
            status_code=503,
            detail="Requested Lark broker image is not configured",
            headers=conflict_headers,
        )
    if runtime and LARK_CLI_BROKER_IMAGE and not broker:
        raise HTTPException(
            status_code=409,
            detail="Configured Lark broker is required; refresh provisioner capabilities",
            headers=conflict_headers,
        )


def _runtime_provided_extra_mounts(
    extra_mounts: list["ExtraMount"] | None,
    *,
    provision_lark_cli_runtime: bool,
    provision_lark_cli_broker: bool = False,
) -> list["ExtraMount"]:
    """Drop lark-cli extra mounts the init container / broker sidecar supersede.

    Pattern A (init container + emptyDir) provides
    ``/mnt/integrations/lark-cli/runtime``, so a hostPath/PVC mount at the same
    path would collide — it is dropped, leaving the per-user ``config`` /
    ``config/locks`` / ``data`` mounts intact. The nested locks mount is writable
    so lark-cli can coordinate API calls while the config root remains read-only.

    Pattern B (broker sidecar) additionally moves all three mounts off the
    *sandbox* container and into the sidecar, so those are dropped here too —
    the sandbox never sees plaintext credentials.
    """
    dropped: set[str] = set()
    if _lark_cli_broker_enabled(provision_lark_cli_broker):
        dropped = {
            LARK_CLI_RUNTIME_CONTAINER_PATH,
            LARK_CLI_CONFIG_CONTAINER_PATH,
            LARK_CLI_LOCKS_CONTAINER_PATH,
            LARK_CLI_DATA_CONTAINER_PATH,
        }
    elif _lark_cli_runtime_enabled(provision_lark_cli_runtime):
        dropped = {LARK_CLI_RUNTIME_CONTAINER_PATH}
    if not extra_mounts or not dropped:
        return list(extra_mounts or [])
    return [mount for mount in extra_mounts if posixpath.normpath(mount.container_path) not in dropped]


def _lark_broker_credential_mounts(
    extra_mounts: list["ExtraMount"] | None,
    *,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
) -> dict[str, "ExtraMount"]:
    """Extract the config/locks/data mounts the broker sidecar needs.

    Keyed by container path so the caller can wire each into the sidecar's fixed
    ``/var/lark/{config,config/locks,data}`` paths.
    """
    result: dict[str, ExtraMount] = {}
    for mount in _validated_extra_mounts(
        extra_mounts,
        skills_container_path=skills_container_path,
    ):
        normalized = posixpath.normpath(mount.container_path)
        if normalized in (
            LARK_CLI_CONFIG_CONTAINER_PATH,
            LARK_CLI_LOCKS_CONTAINER_PATH,
            LARK_CLI_DATA_CONTAINER_PATH,
        ):
            result[normalized] = mount
    return result


def _extra_mount_pvc_sub_path(host_path: str) -> str:
    host_base_dir = _host_base_dir_for_extra_mounts()
    if not _is_path_under_base(host_path, host_base_dir):
        raise HTTPException(status_code=400, detail=f"Extra mount host path is outside DeerFlow state: {host_path}")

    if _is_windows_host_path(host_base_dir):
        try:
            rel_parts = [
                part
                for part in PureWindowsPath(ntpath.normpath(host_path))
                .relative_to(PureWindowsPath(ntpath.normpath(host_base_dir)))
                .parts
                if part and part != "."
            ]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Extra mount host path is outside DeerFlow state: {host_path}") from exc
    else:
        rel_path = posixpath.relpath(posixpath.normpath(host_path), posixpath.normpath(host_base_dir))
        rel_parts = [part for part in rel_path.split("/") if part and part != "."]
    if not rel_parts or any(part == ".." or "\\" in part or "\x00" in part for part in rel_parts):
        raise HTTPException(status_code=400, detail=f"Invalid extra mount host path: {host_path}")
    return posixpath.join("deer-flow", *rel_parts)


# ── K8s client setup ────────────────────────────────────────────────────

core_v1: k8s_client.CoreV1Api | None = None


_INSECURE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _INSECURE_ENV_VALUES


def _url_hostname(url: str | None) -> str | None:
    """Return the hostname of ``url``, or None when it is missing or malformed."""
    try:
        return urlsplit(url or "").hostname
    except ValueError:
        return None


def _is_unspecified_address(hostname: str) -> bool:
    try:
        return ipaddress.ip_address(hostname).is_unspecified
    except ValueError:
        return False


def _certificate_name(hostname: str, source: str) -> str:
    """Normalize ``hostname`` the way the client does before matching a certificate.

    urllib3 IDNA-encodes and lowercases the host when it builds the pool, then
    strips trailing dots before the handshake.  ``assert_hostname`` bypasses both
    steps, so a kubeconfig with a trailing-dot or internationalized name would
    otherwise be matched raw and a valid certificate rejected.  A name the client
    cannot parse fails here, with the setting that supplied it.
    """
    try:
        normalized = urllib3.util.url._normalize_host(hostname, scheme="https") or hostname
    except ValueError as exc:
        raise RuntimeError(f"{source} is not a usable certificate name: {hostname!r} ({exc})") from exc
    return normalized.rstrip(".")


def _configure_k8s_api_tls(configuration: k8s_client.Configuration, api_server: str) -> None:
    """Point the client at ``api_server`` without also trusting every certificate.

    The kubeconfig usually carries a CA and verifies the server certificate, but
    its address (often ``127.0.0.1`` or ``localhost``) is unreachable from inside
    the container.  Rewriting the host also changes the name the certificate must
    match, so we reuse the kubeconfig's own TLS material and keep verification on.
    Only an explicit opt-in disables verification.
    """
    try:
        parsed = urlsplit(api_server)
    except ValueError as exc:
        raise RuntimeError(f"K8S_API_SERVER is not a valid URL: {exc}") from exc
    insecure = _env_flag("K8S_API_SERVER_INSECURE")

    if parsed.scheme != "https":
        raise RuntimeError(
            "K8S_API_SERVER must use the https:// scheme; the Kubernetes API credential "
            "would otherwise be sent in cleartext. K8S_API_SERVER_INSECURE only disables "
            "certificate verification, which a self-signed local cluster still serves over "
            "TLS, so it does not allow a cleartext address."
        )
    if not parsed.hostname:
        raise RuntimeError("K8S_API_SERVER must include a host, for example https://host.docker.internal:26443")

    # The kubeconfig address is the name the client verified before the rewrite,
    # so it is the name to keep verifying against unless told otherwise.
    original_hostname = _url_hostname(configuration.host)
    configuration.host = api_server

    if insecure:
        if os.environ.get("K8S_API_SERVER_CA_FILE"):
            logger.warning("K8S_API_SERVER_INSECURE is set; K8S_API_SERVER_CA_FILE is not used for verification")
        if os.environ.get("K8S_API_SERVER_TLS_SERVER_NAME"):
            logger.warning("K8S_API_SERVER_INSECURE is set; ignoring K8S_API_SERVER_TLS_SERVER_NAME")
        configuration.verify_ssl = False
        logger.warning(
            "K8S_API_SERVER_INSECURE is set: TLS verification for the Kubernetes API is "
            "disabled. Use this only for a trusted local cluster."
        )
        return

    if not configuration.verify_ssl:
        logger.warning(
            "The kubeconfig disables TLS verification, but K8S_API_SERVER rewrites the "
            "address to a different network path, so verification is re-enabled. Set "
            "K8S_API_SERVER_INSECURE=1 to keep it disabled."
        )
    configuration.verify_ssl = True

    ca_file = (os.environ.get("K8S_API_SERVER_CA_FILE") or "").strip()
    if ca_file:
        # Keep one absolute path whether the client opens it now or the pool
        # opens it on the first request; relative paths are relative to the
        # provisioner working directory in both cases.
        ca_file = os.path.abspath(ca_file)
        if not os.path.isfile(ca_file):
            raise RuntimeError(f"K8S_API_SERVER_CA_FILE does not exist inside the container: {ca_file}")
        configuration.ssl_ca_cert = ca_file

    tls_server_name = (os.environ.get("K8S_API_SERVER_TLS_SERVER_NAME") or "").strip()
    name_source = "K8S_API_SERVER_TLS_SERVER_NAME"
    if not tls_server_name:
        # Respect a tls-server-name already configured in the kubeconfig.
        tls_server_name = getattr(configuration, "tls_server_name", None)
        name_source = "The kubeconfig tls-server-name"
    if not tls_server_name and original_hostname and original_hostname != parsed.hostname:
        # A privately issued certificate can carry any address as an IP SAN,
        # including a wildcard bind address, so keep the name the client used.
        tls_server_name = original_hostname
        name_source = "The kubeconfig address"
        if _is_unspecified_address(original_hostname):
            # A wildcard address is only usable when the certificate lists it.
            # Say so, because a DNS-only certificate fails the match here.
            logger.warning(
                "Verifying the Kubernetes API certificate against the kubeconfig address %s. "
                "If the certificate does not list that address, set "
                "K8S_API_SERVER_TLS_SERVER_NAME to a name it does list.",
                original_hostname,
            )

    if tls_server_name:
        # For DNS names ``tls_server_name`` also sets SNI; ``assert_hostname`` is
        # what urllib3 matches the certificate against, including for IP addresses.
        # Both go through the client's own normalization, which assert_hostname
        # would otherwise skip.
        tls_server_name = _certificate_name(tls_server_name, name_source)
        if hasattr(configuration, "tls_server_name"):
            configuration.tls_server_name = tls_server_name
        configuration.assert_hostname = tls_server_name


def _refresh_credentials_only(configuration: k8s_client.Configuration, refresh_api_key) -> None:
    """Refresh credentials without letting the kubeconfig undo the address override.

    Token, exec and auth-provider kubeconfigs refresh through a hook that copies
    host and TLS settings from the kubeconfig onto whatever configuration it is
    given, and reinstalls itself on it.  Running it on the live configuration
    therefore reverts ``K8S_API_SERVER`` and races with concurrent requests.  Run
    it on a private copy instead and carry back only the credentials.

    The loader also rebinds host and TLS settings on the copy; those rebinds are
    deliberately discarded, and ``api_key`` and ``api_key_prefix`` are the only
    credential fields worth carrying back.  Re-check that when upgrading the
    client.  The copy carries no hook, so a loader that reads a key through the
    configuration cannot re-enter this refresh.
    """
    scratch = copy.copy(configuration)
    scratch.api_key = dict(configuration.api_key)
    scratch.api_key_prefix = dict(configuration.api_key_prefix)
    scratch.refresh_api_key_hook = None
    refresh_api_key(scratch)
    configuration.api_key = scratch.api_key
    configuration.api_key_prefix = scratch.api_key_prefix


def _load_kubeconfig(path: str, ca_file: str | None) -> None:
    """Load ``path``, optionally substituting the cluster CA before it is read.

    The loader resolves ``certificate-authority`` while loading, so a host-only
    path aborts startup before any later override could run.  Embedding the
    mounted bundle in the merged config lets it take effect and puts it in the
    cluster info the exec credential plugin receives.  The merge is a private
    copy: the kubeconfig on disk is never rewritten, and no config persister is
    installed, so a credential refresh cannot write the substitution back.
    """
    if not ca_file:
        k8s_config.load_kube_config(config_file=path)
        return

    merger = k8s_config.kube_config.KubeConfigMerger(path)
    config = merger.config
    current_context = config.value.get("current-context")
    if not current_context:
        raise RuntimeError("the kubeconfig has no current-context, so no cluster can be selected")
    context = config["contexts"].get_with_name(current_context)["context"]
    cluster = config["clusters"].get_with_name(context.value["cluster"])["cluster"]
    # The exec credential plugin receives this cluster dict in
    # KUBERNETES_EXEC_INFO and reads the cluster CA from
    # ``certificate-authority-data``; embed the mounted bundle so the plugin
    # gets it too, instead of a path it may not be able to open.  Embedded data
    # also wins over ``certificate-authority`` in the loader.
    with open(ca_file, "rb") as ca_stream:
        ca_data = base64.b64encode(ca_stream.read()).decode("ascii")
    cluster.value.pop("certificate-authority", None)
    cluster.value["certificate-authority-data"] = ca_data
    loader = k8s_config.kube_config.KubeConfigLoader(config_dict=config, config_base_path=None)
    configuration = k8s_client.Configuration()
    loader.load_and_set(configuration)
    k8s_client.Configuration.set_default(configuration)


def _load_k8s_credentials(ca_file: str | None) -> None:
    # An explicit path may be a late mount for a different cluster, even in a Pod.
    if "KUBECONFIG_PATH" not in os.environ and not os.path.exists(KUBECONFIG_PATH):
        try:
            k8s_config.load_incluster_config()
        except (ConfigException, OSError):
            pass  # Keep waiting for a mount and retry in-cluster config on timeout.
        else:
            logger.info("Loaded in-cluster Kubernetes config")
            return

    _wait_for_kubeconfig()
    if os.path.exists(KUBECONFIG_PATH):
        try:
            _load_kubeconfig(KUBECONFIG_PATH, ca_file)
            logger.info(f"Loaded kubeconfig from {KUBECONFIG_PATH}")
        except Exception as exc:
            raise RuntimeError(f"Failed to load kubeconfig from {KUBECONFIG_PATH}: {exc}") from exc
    else:
        logger.warning(f"Kubeconfig not found at {KUBECONFIG_PATH}; trying in-cluster config")
        try:
            k8s_config.load_incluster_config()
        except Exception as exc:
            raise RuntimeError(f"Failed to initialize Kubernetes client. No kubeconfig at {KUBECONFIG_PATH}, and in-cluster config is unavailable: {exc}") from exc


def _init_k8s_client() -> k8s_client.CoreV1Api:
    """Load kubeconfig from the mounted host config and return a CoreV1Api.

    Tries the mounted kubeconfig first, then falls back to in-cluster
    config (useful if the provisioner itself runs inside K8s).
    """
    k8s_api_server = os.environ.get("K8S_API_SERVER")
    # The variable only means anything with an address override, so an unused one
    # must not fail startup.
    ca_file = ((os.environ.get("K8S_API_SERVER_CA_FILE") or "").strip() if k8s_api_server else "")
    if ca_file:
        # The loader resolves a relative certificate-authority against the
        # kubeconfig's directory, while the check below uses the working
        # directory; pass one absolute path so both open the same file.
        ca_file = os.path.abspath(ca_file)
    if ca_file and not os.path.isfile(ca_file):
        if _env_flag("K8S_API_SERVER_INSECURE"):
            # Verification is off, so a missing bundle cannot break the connection;
            # leave it for the warning in _configure_k8s_api_tls.
            ca_file = ""
        else:
            raise RuntimeError(f"K8S_API_SERVER_CA_FILE does not exist inside the container: {ca_file}")

    _load_k8s_credentials(ca_file if k8s_api_server else None)

    # When connecting from inside Docker to the host's K8s API, the
    # kubeconfig may reference ``localhost`` or ``127.0.0.1``.  We
    # optionally rewrite the server address so it reaches the host.
    if k8s_api_server:
        configuration = k8s_client.Configuration.get_default_copy()
        _configure_k8s_api_tls(configuration, k8s_api_server)

        # Keep the kubeconfig's credential refresh, but run it off the live
        # configuration.  No lock: each credential dict is published whole, and
        # the kubeconfig loader only ever writes api_key, so a request thread
        # never reads a half-updated credential.  An exec plugin runs an
        # unbounded subprocess that must not serialize every request thread.
        refresh_api_key = configuration.refresh_api_key_hook
        if refresh_api_key is not None:

            def _refresh_credentials(cfg, _refresh=refresh_api_key):
                _refresh_credentials_only(cfg, _refresh)

            configuration.refresh_api_key_hook = _refresh_credentials

        api_client = k8s_client.ApiClient(configuration)
        return k8s_client.CoreV1Api(api_client)

    return k8s_client.CoreV1Api()


def _wait_for_kubeconfig(timeout: int = 30) -> None:
    """Wait for kubeconfig file if configured, then continue with fallback support."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(KUBECONFIG_PATH):
            if os.path.isfile(KUBECONFIG_PATH):
                logger.info(f"Found kubeconfig file at {KUBECONFIG_PATH}")
                return
            if os.path.isdir(KUBECONFIG_PATH):
                raise RuntimeError(f"Kubeconfig path is a directory, expected a file at {KUBECONFIG_PATH}.")
            raise RuntimeError(f"Kubeconfig path exists but is not a regular file: {KUBECONFIG_PATH}")
        logger.info(f"Waiting for kubeconfig at {KUBECONFIG_PATH} …")
        time.sleep(2)
    logger.warning(f"Kubeconfig not found at {KUBECONFIG_PATH} after {timeout}s; will attempt in-cluster Kubernetes config")


def _ensure_namespace() -> None:
    """Create the K8s namespace if it does not yet exist."""
    try:
        core_v1.read_namespace(K8S_NAMESPACE)
        logger.info(f"Namespace '{K8S_NAMESPACE}' already exists")
    except ApiException as exc:
        if exc.status == 404:
            ns = k8s_client.V1Namespace(
                metadata=k8s_client.V1ObjectMeta(
                    name=K8S_NAMESPACE,
                    labels={
                        "app.kubernetes.io/name": "deer-flow",
                        "app.kubernetes.io/component": "sandbox",
                    },
                )
            )
            try:
                core_v1.create_namespace(ns)
            except ApiException as create_exc:
                # 409 = AlreadyExists: a replica starting alongside this one
                # created it between our read and our create.
                if create_exc.status != 409:
                    raise
                logger.info(f"Namespace '{K8S_NAMESPACE}' was created concurrently; using it")
                return
            logger.info(f"Created namespace '{K8S_NAMESPACE}'")
        else:
            raise


# ── FastAPI lifespan ─────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global core_v1
    core_v1 = _init_k8s_client()
    _ensure_namespace()
    # Reap leftovers from earlier failed creates even if no create ever runs
    # again. The sweep is best effort and must not stop the provisioner.
    try:
        await asyncio.to_thread(_sweep_orphaned_pods, exclude_sandbox_id="")
    except Exception:  # noqa: BLE001 - a failed sweep must not fail startup
        logger.warning("Orphan sweep at startup failed", exc_info=True)
    logger.info("Provisioner is ready (using host Kubernetes)")
    yield


app = FastAPI(title="DeerFlow Sandbox Provisioner", lifespan=lifespan)

# Known ``error_code`` values for a failed GET /api/sandboxes. The Gateway
# copies only a code from this set and a validated sandbox id; see
# ``ListingError`` for why the free-form ``detail`` stays behind.
LISTING_ERROR_CODES = frozenset(
    {
        "service_list_failed",
        "service_missing_sandbox_id",
        "service_without_endpoint",
        "pod_inspect_failed",
        "pod_metadata_invalid",
    }
)


class ListingError(HTTPException):
    """A ``GET /api/sandboxes`` failure with machine-readable fields.

    ``detail`` stays free-form for a human reading the provisioner log. The
    Gateway reports only the known ``error_code``, the validated ``sandbox_id``
    and the HTTP status: a proxy between them can rewrite the body to echo the
    request headers in any encoding, so the Gateway does not copy ``detail``.
    """

    def __init__(self, *, error_code: str, detail: str, sandbox_id: str | None = None):
        super().__init__(status_code=500, detail=detail)
        self.error_code = error_code
        self.sandbox_id = sandbox_id


@app.exception_handler(ListingError)
async def _listing_error_handler(request: Request, exc: ListingError) -> JSONResponse:
    payload: dict[str, object] = {"detail": exc.detail, "error_code": exc.error_code}
    if exc.sandbox_id is not None:
        payload["sandbox_id"] = exc.sandbox_id
    return JSONResponse(status_code=exc.status_code, content=payload, headers=exc.headers)


@app.middleware("http")
async def verify_api_key(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        # Compare bytes: compare_digest raises TypeError for non-ASCII str,
        # and header values are client-controlled (decoded as latin-1).
        key = request.headers.get("X-API-Key", "").encode("utf-8", "surrogatepass")
        # A Secret mounted through envFrom keeps its trailing newline; strip
        # it so the shared secret compares equal to the Gateway's stripped key.
        configured = PROVISIONER_API_KEY.strip()
        if not configured or not secrets.compare_digest(key, configured.encode("utf-8", "surrogatepass")):
            logger.warning("provisioner auth rejected: %s %s", request.method, request.url.path)
            return Response(status_code=401, content="Unauthorized")
    return await call_next(request)


# ── Request / Response models ───────────────────────────────────────────


class ExtraMount(BaseModel):
    host_path: str
    container_path: str
    read_only: bool = False


class CreateSandboxRequest(BaseModel):
    sandbox_id: str = Field(pattern=SAFE_SANDBOX_ID_PATTERN)
    thread_id: str | None = Field(default=None, pattern=SAFE_THREAD_ID_PATTERN)
    user_id: str = Field(default=DEFAULT_USER_ID, pattern=SAFE_USER_ID_PATTERN)
    extra_mounts: list[ExtraMount] = Field(default_factory=list)
    # Accepted and logged for older Gateway requests; no longer gates mounts.
    include_legacy_skills: bool = False
    # Sent explicitly by new Gateways; the default keeps old Gateways compatible.
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH
    # When true (and LARK_CLI_INIT_IMAGE is configured), provision the sandbox
    # lark-cli runtime via an init container + emptyDir instead of a runtime
    # hostPath/PVC extra mount.
    provision_lark_cli_runtime: bool = False
    # When true (and LARK_CLI_BROKER_IMAGE is configured), provision a lark-cli
    # broker sidecar (Pattern B, issue #4338): a shim in the sandbox forwards to
    # the sidecar, which holds the credentials — so the plaintext config/data are
    # mounted into the sidecar only, never the sandbox. Supersedes the runtime
    # binary + credential mounts when enabled.
    provision_lark_cli_broker: bool = False
    # New Gateways size this from their process-wide subagent capacity. None
    # keeps requests from older Gateways and custom provisioner callers working.
    max_shell_sessions: int | None = Field(default=None, gt=0)
    max_bash_sessions: int | None = Field(default=None, gt=0)
    # Operator ``sandbox.environment`` forwarded by the Gateway. The AIO image
    # reads these to disable optional services (DISABLE_JUPYTER, ...), which is
    # how a deployment lowers idle per-sandbox memory (#3213). Keys the
    # provisioner owns are dropped in ``_build_pod``.
    environment: dict[str, str] = Field(default_factory=dict)

    @field_validator("environment")
    @classmethod
    def _validate_environment(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_SANDBOX_ENVIRONMENT_ENTRIES:
            raise ValueError(f"environment accepts at most {MAX_SANDBOX_ENVIRONMENT_ENTRIES} entries")
        for name, entry in value.items():
            if not SANDBOX_ENVIRONMENT_KEY_PATTERN.fullmatch(name):
                raise ValueError(f"environment key {name!r} must match [A-Za-z_][A-Za-z0-9_]* and be at most 64 characters")
            if "\x00" in entry:
                raise ValueError(f"environment value for {name!r} contains a NUL byte")
            if len(entry) > MAX_SANDBOX_ENVIRONMENT_VALUE_CHARS:
                raise ValueError(f"environment value for {name!r} exceeds {MAX_SANDBOX_ENVIRONMENT_VALUE_CHARS} characters")
        return value


class SandboxResponse(BaseModel):
    sandbox_id: str
    sandbox_url: str
    status: str
    max_shell_sessions: int | None = None
    max_bash_sessions: int | None = None
    container_id: str | None = None
    lark_cli_broker: bool | None = None
    sandbox_crash_looping: bool = False
    pod_ready: bool = False
    service_pod_uid: str | None = None


class SandboxPresenceResponse(BaseModel):
    sandbox_id: str
    exists: bool
    container_id: str | None = None


# ── K8s resource helpers ─────────────────────────────────────────────────


def _pod_name(sandbox_id: str) -> str:
    return f"sandbox-{_validate_sandbox_id(sandbox_id)}"


def _svc_name(sandbox_id: str) -> str:
    return f"sandbox-{_validate_sandbox_id(sandbox_id)}-svc"


def _sandbox_url(sandbox_id: str, node_port: int | None = None) -> str:
    """Build the sandbox access URL for the configured Service mode."""
    if SANDBOX_SERVICE_TYPE == "ClusterIP":
        return f"http://{_svc_name(sandbox_id)}.{K8S_NAMESPACE}.svc.cluster.local:{SANDBOX_CONTAINER_PORT}"
    if node_port is None:
        raise RuntimeError("node_port is required when SANDBOX_SERVICE_TYPE=NodePort")
    return f"http://{NODE_HOST}:{node_port}"


def _build_extra_volumes(
    extra_mounts: list[ExtraMount] | None = None,
    *,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
) -> list[k8s_client.V1Volume]:
    """Build hostPath extras; _build_volumes alone declares the user-data PVC."""
    volumes: list[k8s_client.V1Volume] = []
    for index, mount in enumerate(
        _validated_extra_mounts(
            extra_mounts,
            skills_container_path=skills_container_path,
        )
    ):
        if USERDATA_PVC_NAME:
            # _build_volumes already declares this claim as user-data. Reuse
            # that volume with per-mount subPaths instead of republishing it.
            continue

        volumes.append(
            k8s_client.V1Volume(
                name=_extra_mount_volume_name(index),
                host_path=k8s_client.V1HostPathVolumeSource(
                    path=mount.host_path,
                    type="Directory" if mount.read_only else "DirectoryOrCreate",
                ),
            )
        )
    return volumes


def _build_extra_volume_mounts(
    extra_mounts: list[ExtraMount] | None = None,
    *,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
) -> list[k8s_client.V1VolumeMount]:
    """Reference the shared PVC declared by _build_volumes, or hostPath extras."""
    mounts: list[k8s_client.V1VolumeMount] = []
    for index, mount in enumerate(
        _validated_extra_mounts(
            extra_mounts,
            skills_container_path=skills_container_path,
        )
    ):
        volume_mount = k8s_client.V1VolumeMount(
            name=USERDATA_VOLUME_NAME if USERDATA_PVC_NAME else _extra_mount_volume_name(index),
            mount_path=mount.container_path,
            read_only=mount.read_only,
        )
        if USERDATA_PVC_NAME:
            volume_mount.sub_path = _extra_mount_pvc_sub_path(mount.host_path)
        mounts.append(volume_mount)
    return mounts


def _build_volumes(
    thread_id: str,
    user_id: str = DEFAULT_USER_ID,
    *,
    extra_mounts: list[ExtraMount] | None = None,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
    provision_lark_cli_runtime: bool = False,
    provision_lark_cli_broker: bool = False,
) -> list[k8s_client.V1Volume]:
    """Build volume list: PVC when configured, otherwise hostPath.

    Skills are split into public, per-user custom, and legacy (global-custom)
    volumes so that ``<skills-root>/{public,custom,legacy}/`` paths resolve
    correctly inside the sandbox — matching the hostPath layout produced by
    ``LocalSandboxProvider`` and ``AioSandboxProvider``.
    """
    _validate_thread_id(thread_id)
    _validate_user_id(user_id)
    volumes: list[k8s_client.V1Volume] = []
    skills_root = _normalize_skills_container_path(skills_container_path)
    managed_skill_paths = _managed_skill_category_mount_paths(skills_root)
    validated_extra_mounts = _validated_extra_mounts(
        extra_mounts,
        skills_container_path=skills_root,
    )
    skill_overrides = {
        posixpath.normpath(mount.container_path)
        for mount in validated_extra_mounts
        if posixpath.normpath(mount.container_path)
        in managed_skill_paths
    }
    all_skill_categories_overridden = managed_skill_paths <= skill_overrides

    # ── Skills volumes ────────────────────────────────────────────────

    if SKILLS_PVC_NAME and not all_skill_categories_overridden:
        # An unrestricted thread keeps the operator-provided skills PVC root.
        logger.warning(
            "SKILLS_PVC_NAME is set — three-way skills layout is not supported in PVC mode yet; "
            "falling back to single %s mount",
            skills_root,
        )
        volumes.append(
            k8s_client.V1Volume(
                name="skills",
                persistent_volume_claim=k8s_client.V1PersistentVolumeClaimVolumeSource(
                    claim_name=SKILLS_PVC_NAME,
                    read_only=True,
                ),
            )
        )
    elif not SKILLS_PVC_NAME:
        # hostPath mode: three-way layout
        public_path = join_host_path(DEER_FLOW_HOST_BASE_DIR, "skills_view", "public")
        if posixpath.join(skills_root, "public") not in skill_overrides:
            volumes.append(
                k8s_client.V1Volume(
                    name="skills-public",
                    host_path=k8s_client.V1HostPathVolumeSource(
                        path=public_path,
                        type="Directory",
                    ),
                )
            )

        user_custom_path = join_host_path(
            DEER_FLOW_HOST_BASE_DIR,
            "users",
            user_id,
            "skills_view",
            "custom",
        )
        if posixpath.join(skills_root, "custom") not in skill_overrides:
            volumes.append(
                k8s_client.V1Volume(
                    name="skills-custom",
                    host_path=k8s_client.V1HostPathVolumeSource(
                        path=user_custom_path,
                        type="Directory",
                    ),
                )
            )

        legacy_path = join_host_path(
            DEER_FLOW_HOST_BASE_DIR, "users", user_id, "skills_view", "legacy"
        )
        if posixpath.join(skills_root, "legacy") not in skill_overrides:
            volumes.append(
                k8s_client.V1Volume(
                    name="skills-legacy",
                    host_path=k8s_client.V1HostPathVolumeSource(
                        path=legacy_path,
                        type="Directory",
                    ),
                )
            )

    # ── User-data volume ──────────────────────────────────────────────

    if USERDATA_PVC_NAME:
        userdata_vol = k8s_client.V1Volume(
            name=USERDATA_VOLUME_NAME,
            persistent_volume_claim=k8s_client.V1PersistentVolumeClaimVolumeSource(
                claim_name=USERDATA_PVC_NAME,
            ),
        )
    else:
        userdata_vol = k8s_client.V1Volume(
            name=USERDATA_VOLUME_NAME,
            host_path=k8s_client.V1HostPathVolumeSource(
                path=join_host_path(THREADS_HOST_PATH, _thread_directory_name(thread_id), "user-data"),
                type="DirectoryOrCreate",
            ),
        )

    volumes.append(userdata_vol)
    volumes.extend(
        _build_extra_volumes(
            _runtime_provided_extra_mounts(
                validated_extra_mounts,
                provision_lark_cli_runtime=provision_lark_cli_runtime,
                provision_lark_cli_broker=provision_lark_cli_broker,
            ),
            skills_container_path=skills_root,
        )
    )
    # The runtime emptyDir is shared by the init container (writer) and the
    # sandbox container (reader) in both Pattern A and Pattern B (shim).
    if _lark_cli_runtime_enabled(provision_lark_cli_runtime) or _lark_cli_broker_enabled(provision_lark_cli_broker):
        volumes.append(
            k8s_client.V1Volume(
                name=LARK_CLI_RUNTIME_VOLUME_NAME,
                empty_dir=k8s_client.V1EmptyDirVolumeSource(),
            )
        )
    # Pattern B: config/locks/data volumes go to the broker sidecar only.
    if _lark_cli_broker_enabled(provision_lark_cli_broker):
        credential_mounts = _lark_broker_credential_mounts(
            validated_extra_mounts,
            skills_container_path=skills_root,
        )
        for container_path, volume_name in (
            (LARK_CLI_CONFIG_CONTAINER_PATH, LARK_BROKER_CONFIG_VOLUME_NAME),
            (LARK_CLI_LOCKS_CONTAINER_PATH, LARK_BROKER_LOCKS_VOLUME_NAME),
            (LARK_CLI_DATA_CONTAINER_PATH, LARK_BROKER_DATA_VOLUME_NAME),
        ):
            mount = credential_mounts.get(container_path)
            if mount is None:
                continue
            if USERDATA_PVC_NAME:
                # Broker credentials use their own subPaths on user-data;
                # only the broker container receives these mounts.
                continue
            volumes.append(
                k8s_client.V1Volume(
                    name=volume_name,
                    host_path=k8s_client.V1HostPathVolumeSource(
                        path=mount.host_path,
                        type="Directory" if mount.read_only else "DirectoryOrCreate",
                    ),
                )
            )
    return volumes


def _build_volume_mounts(
    thread_id: str,
    user_id: str = DEFAULT_USER_ID,
    *,
    extra_mounts: list[ExtraMount] | None = None,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
    provision_lark_cli_runtime: bool = False,
    provision_lark_cli_broker: bool = False,
) -> list[k8s_client.V1VolumeMount]:
    """Build volume mount list, mirroring three-way skills layout.

    Skills are mounted to ``<skills-root>/{public,custom,legacy}/`` so that
    category-aware ``Skill.get_container_path()`` paths resolve correctly.
    PVC mode falls back to a single ``<skills-root>`` mount and can optionally
    scope that mount with ``SKILLS_PVC_SUBPATH_TEMPLATE``.
    """
    _validate_thread_id(thread_id)
    _validate_user_id(user_id)
    mounts: list[k8s_client.V1VolumeMount] = []
    skills_root = _normalize_skills_container_path(skills_container_path)
    managed_skill_paths = _managed_skill_category_mount_paths(skills_root)
    validated_extra_mounts = _validated_extra_mounts(
        extra_mounts,
        skills_container_path=skills_root,
    )
    skill_overrides = {
        posixpath.normpath(mount.container_path)
        for mount in validated_extra_mounts
        if posixpath.normpath(mount.container_path)
        in managed_skill_paths
    }
    all_skill_categories_overridden = managed_skill_paths <= skill_overrides

    if SKILLS_PVC_NAME and not all_skill_categories_overridden:
        skills_mount = k8s_client.V1VolumeMount(
            name="skills",
            mount_path=skills_root,
            read_only=True,
        )
        if SKILLS_PVC_SUBPATH_TEMPLATE:
            skills_mount.sub_path = SKILLS_PVC_SUBPATH_TEMPLATE.format(
                user_id=user_id,
                thread_id=thread_id,
            )
        mounts.append(skills_mount)
    elif not SKILLS_PVC_NAME:
        default_skill_mounts = [
            k8s_client.V1VolumeMount(
                name="skills-public",
                mount_path=posixpath.join(skills_root, "public"),
                read_only=True,
            ),
            k8s_client.V1VolumeMount(
                name="skills-custom",
                mount_path=posixpath.join(skills_root, "custom"),
                read_only=True,
            ),
            k8s_client.V1VolumeMount(
                name="skills-legacy",
                mount_path=posixpath.join(skills_root, "legacy"),
                read_only=True,
            ),
        ]
        mounts.extend(mount for mount in default_skill_mounts if mount.mount_path not in skill_overrides)

    userdata_mount = k8s_client.V1VolumeMount(
        name=USERDATA_VOLUME_NAME,
        mount_path="/mnt/user-data",
        read_only=False,
    )
    if USERDATA_PVC_NAME:
        userdata_mount.sub_path = f"deer-flow/users/{user_id}/threads/{_thread_directory_name(thread_id)}/user-data"
    mounts.append(userdata_mount)
    mounts.extend(
        _build_extra_volume_mounts(
            _runtime_provided_extra_mounts(
                validated_extra_mounts,
                provision_lark_cli_runtime=provision_lark_cli_runtime,
                provision_lark_cli_broker=provision_lark_cli_broker,
            ),
            skills_container_path=skills_root,
        )
    )
    # Sandbox reads the runtime dir (real binary in Pattern A, shim in Pattern B).
    if _lark_cli_runtime_enabled(provision_lark_cli_runtime) or _lark_cli_broker_enabled(provision_lark_cli_broker):
        mounts.append(
            k8s_client.V1VolumeMount(
                name=LARK_CLI_RUNTIME_VOLUME_NAME,
                mount_path=LARK_CLI_RUNTIME_CONTAINER_PATH,
                read_only=True,
            )
        )

    return mounts


def _build_lark_cli_init_containers(
    provision_lark_cli_runtime: bool,
    provision_lark_cli_broker: bool = False,
) -> list[k8s_client.V1Container]:
    """Init container that stages the lark-cli runtime into the shared emptyDir.

    Pattern B (broker) supersedes Pattern A: the broker image's ``install-shim``
    mode writes the forwarding shim; Pattern A's init image copies the real
    binary layout.
    """
    runtime_mount = k8s_client.V1VolumeMount(
        name=LARK_CLI_RUNTIME_VOLUME_NAME,
        mount_path=LARK_CLI_RUNTIME_CONTAINER_PATH,
        read_only=False,
    )
    secure = k8s_client.V1SecurityContext(privileged=False, allow_privilege_escalation=False)
    if _lark_cli_broker_enabled(provision_lark_cli_broker):
        return [
            k8s_client.V1Container(
                name="lark-cli-shim-init",
                image=LARK_CLI_BROKER_IMAGE,
                image_pull_policy="IfNotPresent",
                args=["install-shim", LARK_CLI_RUNTIME_CONTAINER_PATH],
                env=[k8s_client.V1EnvVar(name="LARK_CLI_RUNTIME_DEST", value=LARK_CLI_RUNTIME_CONTAINER_PATH)],
                volume_mounts=[runtime_mount],
                security_context=secure,
            )
        ]
    if not _lark_cli_runtime_enabled(provision_lark_cli_runtime):
        return []
    return [
        k8s_client.V1Container(
            name="lark-cli-init",
            image=LARK_CLI_INIT_IMAGE,
            image_pull_policy="IfNotPresent",
            env=[
                k8s_client.V1EnvVar(
                    name="LARK_CLI_RUNTIME_DEST",
                    value=LARK_CLI_RUNTIME_CONTAINER_PATH,
                )
            ],
            volume_mounts=[runtime_mount],
            security_context=secure,
        )
    ]


def _build_lark_cli_broker_sidecars(
    provision_lark_cli_broker: bool,
    extra_mounts: list[ExtraMount] | None,
    *,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
) -> list[k8s_client.V1Container]:
    """Broker sidecar that holds lark-cli + the per-user credentials (Pattern B).

    The config/locks/data dirs are mounted **only** here (never on the sandbox
    container), so the plaintext app secret / OAuth tokens stay out of the
    sandbox filesystem. The config root is read-only and its nested locks mount
    is writable. The broker serves the command surface on loopback.
    PVC mounts reuse the user-data volume declared solely by _build_volumes.
    """
    if not _lark_cli_broker_enabled(provision_lark_cli_broker):
        return []
    credential_mounts = _lark_broker_credential_mounts(
        extra_mounts,
        skills_container_path=skills_container_path,
    )
    volume_mounts: list[k8s_client.V1VolumeMount] = []
    for container_path, volume_name, sidecar_path in (
        (LARK_CLI_CONFIG_CONTAINER_PATH, LARK_BROKER_CONFIG_VOLUME_NAME, LARK_BROKER_SIDECAR_CONFIG_PATH),
        (LARK_CLI_LOCKS_CONTAINER_PATH, LARK_BROKER_LOCKS_VOLUME_NAME, LARK_BROKER_SIDECAR_LOCKS_PATH),
        (LARK_CLI_DATA_CONTAINER_PATH, LARK_BROKER_DATA_VOLUME_NAME, LARK_BROKER_SIDECAR_DATA_PATH),
    ):
        mount = credential_mounts.get(container_path)
        if mount is None:
            continue
        sidecar_mount = k8s_client.V1VolumeMount(
            name=USERDATA_VOLUME_NAME if USERDATA_PVC_NAME else volume_name,
            mount_path=sidecar_path,
            read_only=mount.read_only,
        )
        if USERDATA_PVC_NAME:
            sidecar_mount.sub_path = _extra_mount_pvc_sub_path(mount.host_path)
        volume_mounts.append(sidecar_mount)
    broker_env = [
        k8s_client.V1EnvVar(name="LARKSUITE_CLI_CONFIG_DIR", value=LARK_BROKER_SIDECAR_CONFIG_PATH),
        k8s_client.V1EnvVar(name="LARKSUITE_CLI_DATA_DIR", value=LARK_BROKER_SIDECAR_DATA_PATH),
    ]
    # Forward the optional subcommand denylist so the broker refuses secret-dump
    # subcommands (issue #4338 hardening); omitted when unset ⇒ nothing blocked.
    if LARK_CLI_BROKER_DENY_SUBCOMMANDS:
        broker_env.append(
            k8s_client.V1EnvVar(
                name="DEERFLOW_LARK_BROKER_DENY_SUBCOMMANDS",
                value=LARK_CLI_BROKER_DENY_SUBCOMMANDS,
            )
        )
    return [
        k8s_client.V1Container(
            name="lark-cli-broker",
            image=LARK_CLI_BROKER_IMAGE,
            image_pull_policy="IfNotPresent",
            args=["serve"],
            env=broker_env,
            volume_mounts=volume_mounts,
            security_context=k8s_client.V1SecurityContext(
                privileged=False,
                allow_privilege_escalation=False,
            ),
        )
    ]


def _pod_environment_value(value: str) -> str:
    """Escape a container value so Kubernetes stores it literally.

    Kubelet treats ``$(NAME)`` in a plain ``env.value`` as a reference to an
    earlier variable and collapses ``$$`` to ``$``. Doubling every dollar sign
    cancels both rewrites, so the container reads the value the operator wrote
    instead of one the API server derived from it.
    """
    return value.replace("$", "$$")


def _sandbox_pod_security_context() -> k8s_client.V1PodSecurityContext | None:
    """Lower the unprivileged port floor when the configured port is below 1024.

    The sandbox container drops NET_BIND_SERVICE, so a low port binds only when
    the Pod network namespace allows unprivileged low ports. Gating on the
    configured port keeps the default configuration free of the sysctl, which
    some clusters reject.
    """
    if SANDBOX_CONTAINER_PORT >= 1024:
        return None
    return k8s_client.V1PodSecurityContext(
        sysctls=[
            k8s_client.V1Sysctl(
                name="net.ipv4.ip_unprivileged_port_start",
                # Match Docker's container default rather than the configured port.
                value="0",
            )
        ]
    )


def _build_pod(
    sandbox_id: str,
    thread_id: str,
    user_id: str = DEFAULT_USER_ID,
    *,
    extra_mounts: list[ExtraMount] | None = None,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
    provision_lark_cli_runtime: bool = False,
    provision_lark_cli_broker: bool = False,
    max_shell_sessions: int | None = None,
    max_bash_sessions: int | None = None,
    environment: dict[str, str] | None = None,
) -> k8s_client.V1Pod:
    """Construct a Pod manifest for a single sandbox."""
    _validate_sandbox_id(sandbox_id)
    _validate_thread_id(thread_id)
    _validate_user_id(user_id)
    _validate_lark_provisioning_request(provision_lark_cli_runtime, provision_lark_cli_broker)
    init_containers = (
        _build_lark_cli_init_containers(provision_lark_cli_runtime, provision_lark_cli_broker) or None
    )
    sandbox_env: list[k8s_client.V1EnvVar] = []
    if max_bash_sessions is not None:
        sandbox_env.append(k8s_client.V1EnvVar(name="AIO_BASH_MAX_SESSIONS", value=_pod_environment_value(str(max_bash_sessions))))
    if max_shell_sessions is not None:
        sandbox_env.append(
            k8s_client.V1EnvVar(
                name="MAX_SHELL_SESSIONS",
                value=_pod_environment_value(str(max_shell_sessions)),
            )
        )
    if _lark_cli_broker_enabled(provision_lark_cli_broker):
        sandbox_env.append(
            k8s_client.V1EnvVar(
                name="DEERFLOW_LARK_BROKER_URL",
                value=_pod_environment_value(LARK_BROKER_URL),
            )
        )
    for name, value in sorted((environment or {}).items()):
        if name in RESERVED_SANDBOX_ENVIRONMENT_KEYS:
            continue
        sandbox_env.append(k8s_client.V1EnvVar(name=name, value=_pod_environment_value(value)))
    return k8s_client.V1Pod(
        metadata=k8s_client.V1ObjectMeta(
            name=_pod_name(sandbox_id),
            namespace=K8S_NAMESPACE,
            labels={
                "app": "deer-flow-sandbox",
                "sandbox-id": sandbox_id,
                "app.kubernetes.io/name": "deer-flow",
                "app.kubernetes.io/component": "sandbox",
            },
        ),
        spec=k8s_client.V1PodSpec(
            # Sandbox code never calls the Kubernetes API and must not receive
            # the namespace's default ServiceAccount token. Service-link
            # environment variables would also expose other Services in the
            # namespace; sandbox code receives any needed endpoint explicitly
            # through sandbox_env.
            automount_service_account_token=False,
            enable_service_links=False,
            security_context=_sandbox_pod_security_context(),
            containers=[
                k8s_client.V1Container(
                    name="sandbox",
                    image=SANDBOX_IMAGE,
                    image_pull_policy="IfNotPresent",
                    env=sandbox_env or None,
                    ports=[
                        k8s_client.V1ContainerPort(
                            name="http",
                            container_port=SANDBOX_CONTAINER_PORT,
                            protocol="TCP",
                        )
                    ],
                    readiness_probe=k8s_client.V1Probe(
                        http_get=k8s_client.V1HTTPGetAction(
                            path="/v1/sandbox",
                            port=SANDBOX_CONTAINER_PORT,
                        ),
                        initial_delay_seconds=SANDBOX_READINESS_INITIAL_DELAY_SECONDS,
                        period_seconds=SANDBOX_READINESS_PERIOD_SECONDS,
                        timeout_seconds=3,
                        failure_threshold=3,
                    ),
                    liveness_probe=k8s_client.V1Probe(
                        http_get=k8s_client.V1HTTPGetAction(
                            path="/v1/sandbox",
                            port=SANDBOX_CONTAINER_PORT,
                        ),
                        initial_delay_seconds=10,
                        period_seconds=10,
                        timeout_seconds=3,
                        failure_threshold=3,
                    ),
                    resources=SANDBOX_RESOURCES,
                    volume_mounts=_build_volume_mounts(
                        thread_id,
                        user_id=user_id,
                        extra_mounts=extra_mounts,
                        skills_container_path=skills_container_path,
                        provision_lark_cli_runtime=provision_lark_cli_runtime,
                        provision_lark_cli_broker=provision_lark_cli_broker,
                    ),
                    # Sandbox code is untrusted, model-authored code, so match
                    # the local Docker backend's hardening: drop every
                    # capability except the set the AIO image's root entrypoint
                    # needs (create the runtime user, su to it, write nginx
                    # logs, chmod /run/user/1000), and block setuid/sudo from
                    # gaining new privileges.
                    # See backend/packages/harness/deerflow/community/aio_sandbox/local_backend.py.
                    security_context=k8s_client.V1SecurityContext(
                        privileged=False,
                        allow_privilege_escalation=False,
                        capabilities=k8s_client.V1Capabilities(
                            drop=["ALL"],
                            add=["CHOWN", "FOWNER", "SETUID", "SETGID", "DAC_OVERRIDE"],
                        ),
                    ),
                ),
                *_build_lark_cli_broker_sidecars(
                    provision_lark_cli_broker,
                    extra_mounts,
                    skills_container_path=skills_container_path,
                ),
            ],
            init_containers=init_containers,
            volumes=_build_volumes(
                thread_id,
                user_id=user_id,
                extra_mounts=extra_mounts,
                skills_container_path=skills_container_path,
                provision_lark_cli_runtime=provision_lark_cli_runtime,
                provision_lark_cli_broker=provision_lark_cli_broker,
            ),
            restart_policy="Always",
        ),
    )


_SERVICE_POD_UID = "deer-flow/pod-uid"


def _build_service(sandbox_id: str, *, pod_uid: str | None = None) -> k8s_client.V1Service:
    """Construct a Service manifest for the configured access mode."""
    _validate_sandbox_id(sandbox_id)
    return k8s_client.V1Service(
        metadata=k8s_client.V1ObjectMeta(
            name=_svc_name(sandbox_id),
            namespace=K8S_NAMESPACE,
            annotations={_SERVICE_POD_UID: pod_uid} if pod_uid else None,
            labels={
                "app": "deer-flow-sandbox",
                "sandbox-id": sandbox_id,
                "app.kubernetes.io/name": "deer-flow",
                "app.kubernetes.io/component": "sandbox",
            },
        ),
        spec=k8s_client.V1ServiceSpec(
            type=SANDBOX_SERVICE_TYPE,
            ports=[
                k8s_client.V1ServicePort(
                    name="http",
                    port=SANDBOX_CONTAINER_PORT,
                    target_port=SANDBOX_CONTAINER_PORT,
                    protocol="TCP",
                )
            ],
            selector={
                "sandbox-id": sandbox_id,
            },
        ),
    )


def _url_from_service(svc, sandbox_id: str) -> str | None:
    """Build the backend-facing sandbox URL from an already-fetched Service."""
    if SANDBOX_SERVICE_TYPE == "ClusterIP":
        return _sandbox_url(sandbox_id)

    for port in svc.spec.ports or []:
        if port.name == "http" and port.node_port:
            return _sandbox_url(sandbox_id, node_port=port.node_port)
    return None


def _api_error_reason(exc) -> str:
    """Readable reason for an ``ApiException`` whose ``reason`` may be unset.

    ``ApiException(status=503)`` leaves ``reason`` as ``None``; formatting it
    directly puts "None" in the HTTP detail and the warning log. The status
    code is always present, so fall back to it. Other exceptions (for example a
    ``RuntimeError`` from metadata validation) keep their own text.
    """
    if not isinstance(exc, ApiException):
        return str(exc)
    return exc.reason or f"HTTP {exc.status}"


def _read_service_endpoint(sandbox_id: str, *, tolerate_read_errors: bool = False) -> tuple[k8s_client.V1Service, str] | None:
    """Keep the Service snapshot that supplied the URL for binding verification."""
    try:
        svc = core_v1.read_namespaced_service(_svc_name(sandbox_id), K8S_NAMESPACE)
    except ApiException as exc:
        if exc.status == 404:
            return None
        if tolerate_read_errors and exc.status not in {401, 403}:
            logger.warning(
                "Transient error reading Service %s: status=%s reason=%s",
                _svc_name(sandbox_id),
                exc.status,
                _api_error_reason(exc),
            )
            return None
        raise

    url = _url_from_service(svc, sandbox_id)
    return (svc, url) if url else None


def _service_confirmed_absent(sandbox_id: str) -> bool:
    """Whether the sandbox Service is confirmed missing.

    A Service write that reports an error may still have committed: a peer
    that discovers the Service can already serve the sandbox Pod through it.
    Only a 404 confirms absence; any other outcome keeps the Pod.
    """
    try:
        core_v1.read_namespaced_service(_svc_name(sandbox_id), K8S_NAMESPACE)
    except ApiException as exc:
        if exc.status != 404:
            logger.warning("Service %s absence check failed: %s", _svc_name(sandbox_id), _api_error_reason(exc))
        return exc.status == 404
    except urllib3.exceptions.HTTPError as exc:
        # A transport failure leaves the Service state unknown; keep the Pod
        # and let this request report the original creation error instead.
        logger.warning("Transient error confirming Service %s absence: %s", _svc_name(sandbox_id), exc)
        return False
    return False


def _mark_pod_adopted(sandbox_id: str, *, expected_uid: str) -> k8s_client.V1Pod:
    """Mark the Pod this create is about to serve so a rollback cannot remove it.

    Every create that serves a Pod it did not create records this mark before
    returning Running: a create that lost the Pod race, a create whose own Pod
    was replaced, and an existing sandbox served by the fast path. The
    strategic merge patch carries the UID the caller attested (before the
    access-URL wait, the UID it just read) in ``metadata.uid``; that field is
    immutable, so the API server rejects the patch when the name now addresses
    a same-name replacement and the mark never lands on it. With a matching
    UID the patch merges only the adoption key, leaving any other annotations
    intact. A
    successful patch bumps the Pod's resourceVersion, so a rollback that
    already read the Pod fails its conditional delete, and a rollback that
    reads it afterwards sees the mark and keeps the Pod. Returns the patched
    Pod so the caller can reject a Pod that started terminating after the
    response was attested.
    """
    target = _pod_name(sandbox_id)
    if not expected_uid:
        raise HTTPException(status_code=500, detail=f"Could not adopt Pod {target}: no attested UID")
    try:
        return core_v1.patch_namespaced_pod(
            target,
            K8S_NAMESPACE,
            {"metadata": {"uid": expected_uid, "annotations": {"deer-flow/adopted": expected_uid}}},
        )
    except ApiException as exc:
        if exc.status in {409, 422}:
            raise HTTPException(status_code=409, detail="Existing sandbox was replaced while this request attested it") from exc
        raise HTTPException(status_code=500, detail=f"Could not adopt Pod {target}: {_api_error_reason(exc)}") from exc
    except urllib3.exceptions.HTTPError as exc:
        raise HTTPException(status_code=500, detail=f"Could not adopt Pod {target}: {exc}") from exc


def _adopt_attested_pod(sandbox_id: str, response) -> None:
    """Mark the attested Pod and verify it is still the one the response names.

    A metadata patch can succeed on a Pod that started terminating after the
    response was built, and the name can address a replacement by the time the
    mark lands. A create must not report either as ready.
    """
    adopted_pod = _mark_pod_adopted(sandbox_id, expected_uid=response.container_id)
    metadata = getattr(adopted_pod, "metadata", None)
    if metadata is None:
        raise HTTPException(status_code=500, detail=f"Could not verify Pod {_pod_name(sandbox_id)} after adopting it")
    if getattr(metadata, "deletion_timestamp", None):
        raise HTTPException(status_code=409, detail="Existing sandbox is still terminating")
    adopted_uid = getattr(metadata, "uid", None)
    if adopted_uid is not None and response.container_id is not None and adopted_uid != response.container_id:
        raise HTTPException(status_code=409, detail="Existing sandbox was replaced while this request attested it")


def _pre_adopt_racing_pod(sandbox_id: str) -> None:
    """Best-effort adoption mark before the access-URL wait.

    A create that lost the Pod race creates the Service and then waits for an
    access URL. During that wait a concurrent creator's rollback can still
    delete the Pod: the rollback knows only the UID it created and has already
    seen the Service absent. Marking before the wait bumps the Pod's
    resourceVersion and records the adoption, so that rollback keeps it. The
    mark must carry the Pod UID, which the 409 response does not return, so
    read it once. The final response read still attests the Pod and marks it
    again; a failure here only leaves that shorter window.
    """
    target = _pod_name(sandbox_id)
    try:
        pod = core_v1.read_namespaced_pod(target, K8S_NAMESPACE)
    except (ApiException, urllib3.exceptions.HTTPError) as exc:
        logger.info("Could not pre-adopt Pod %s: %s", target, _api_error_reason(exc))
        return
    metadata = getattr(pod, "metadata", None)
    uid = getattr(metadata, "uid", None) if metadata is not None else None
    if not uid or getattr(metadata, "deletion_timestamp", None):
        return
    try:
        _mark_pod_adopted(sandbox_id, expected_uid=uid)
    except HTTPException as exc:
        logger.warning("Could not pre-adopt Pod %s: %s", target, exc.detail)


def _delete_pod_unless_adopted(sandbox_id: str, *, expected_uid: str | None = None, pod_name: str | None = None) -> bool:
    """Delete a Pod unless a create adopted it or it is not the expected Pod.

    The read and the delete share one snapshot. An adoption mark
    (``deer-flow/adopted``) carrying this Pod's UID, or the legacy ``true``
    value written by a create that could not attest the UID, means a peer
    already serves the Pod. A mark carrying another UID belongs to a Pod that
    has since been replaced and is ignored. The conditional delete is fenced
    on the UID and resourceVersion just read, so an adoption that lands in
    between aborts it either way: a sandbox that a concurrent creator has just
    started serving is never torn down. ``expected_uid`` rejects a same-name
    replacement, and ``pod_name`` pins the object a sweep listed. An
    unreadable state keeps the Pod too. Returns whether the delete ran.
    """
    target = pod_name or _pod_name(sandbox_id)
    try:
        pod = core_v1.read_namespaced_pod(target, K8S_NAMESPACE)
    except ApiException as exc:
        if exc.status != 404:
            logger.warning("Could not read Pod %s before deletion: %s", target, _api_error_reason(exc))
        return False
    except urllib3.exceptions.HTTPError as exc:
        logger.warning("Could not read Pod %s before deletion: %s", target, exc)
        return False
    adopted = (pod.metadata.annotations or {}).get("deer-flow/adopted")
    if adopted == "true" or (adopted is not None and adopted == pod.metadata.uid):
        logger.info("Kept Pod %s: a concurrent create adopted it", target)
        return False
    if adopted is not None:
        logger.info("Ignoring stale adoption mark %s on Pod %s", adopted, target)
    if expected_uid is not None and pod.metadata.uid != expected_uid:
        logger.info("Kept Pod %s: it was replaced after it was selected", target)
        return False
    try:
        core_v1.delete_namespaced_pod(
            target,
            K8S_NAMESPACE,
            body=k8s_client.V1DeleteOptions(
                preconditions=k8s_client.V1Preconditions(
                    uid=pod.metadata.uid,
                    resource_version=pod.metadata.resource_version,
                )
            ),
        )
    except (ApiException, urllib3.exceptions.HTTPError) as exc:
        logger.info("Kept Pod %s: conditional delete did not run (%s)", target, _api_error_reason(exc))
        return False
    return True


_ORPHAN_POD_GRACE_SECONDS = 600


def _sweep_orphaned_pods(*, exclude_sandbox_id: str) -> None:
    """Delete sandbox Pods that no Service adopted and that outlived the grace period.

    A create whose Pod write committed while its Service write failed and whose
    absence check could not run leaves a Pod nothing addresses: list_sandboxes
    enumerates Services, so neither the Gateway nor a retry would find it again.
    Sweeping on create and at startup reaps those leftovers; the grace period
    keeps a freshly created Pod from being considered. Each candidate is
    re-read and deleted only while its listed UID still matches, so a same-name
    replacement and a Pod with a live adoption mark are left alone. The Service
    is read again immediately before the delete: the list can predate a Service
    created or restored after it was taken.
    """
    try:
        services = core_v1.list_namespaced_service(K8S_NAMESPACE, label_selector="app=deer-flow-sandbox").items or []
        pods = core_v1.list_namespaced_pod(K8S_NAMESPACE, label_selector="app=deer-flow-sandbox").items or []
    except (ApiException, urllib3.exceptions.HTTPError) as exc:
        logger.warning("Could not list sandbox objects for orphan sweep: %s", _api_error_reason(exc))
        return
    serviced = {((service.metadata.labels or {}).get("sandbox-id")) for service in services}
    now = time.time()
    for pod in pods:
        sandbox_id = (pod.metadata.labels or {}).get("sandbox-id")
        if not sandbox_id or not _SAFE_SANDBOX_ID_RE.fullmatch(sandbox_id) or sandbox_id == exclude_sandbox_id or sandbox_id in serviced:
            continue
        created_at = getattr(pod.metadata, "creation_timestamp", None)
        if created_at is None or now - created_at.timestamp() < _ORPHAN_POD_GRACE_SECONDS:
            continue
        expected_uid = getattr(pod.metadata, "uid", None)
        if not expected_uid:
            logger.warning("Skipped orphan sweep for Pod %s: no UID in the list response", pod.metadata.name)
            continue
        if not _service_confirmed_absent(sandbox_id):
            logger.info("Kept orphaned Pod %s: a Service is present or its state is unknown", pod.metadata.name)
            continue
        if _delete_pod_unless_adopted(sandbox_id, expected_uid=expected_uid, pod_name=pod.metadata.name):
            logger.info("Swept orphaned Pod %s: no Service after %s s", pod.metadata.name, _ORPHAN_POD_GRACE_SECONDS)


def _pod_shell_capacity(pod) -> int:
    containers = getattr(getattr(pod, "spec", None), "containers", None) or []
    sandbox_container = next((container for container in containers if getattr(container, "name", None) == "sandbox"), None)
    for env_var in getattr(sandbox_container, "env", None) or []:
        if getattr(env_var, "name", None) != "MAX_SHELL_SESSIONS":
            continue
        try:
            value = int(env_var.value)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Persisted sandbox has an invalid MAX_SHELL_SESSIONS value") from exc
        if value <= 0:
            raise RuntimeError("Persisted sandbox has an invalid MAX_SHELL_SESSIONS value")
        return value
    return DEFAULT_MAX_SHELL_SESSIONS


def _pod_bash_capacity(pod) -> int:
    containers = getattr(getattr(pod, "spec", None), "containers", None) or []
    sandbox_container = next((container for container in containers if getattr(container, "name", None) == "sandbox"), None)
    for env_var in getattr(sandbox_container, "env", None) or []:
        if getattr(env_var, "name", None) != "AIO_BASH_MAX_SESSIONS":
            continue
        try:
            value = int(env_var.value)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Persisted sandbox has an invalid AIO_BASH_MAX_SESSIONS value") from exc
        if value <= 0:
            raise RuntimeError("Persisted sandbox has an invalid AIO_BASH_MAX_SESSIONS value")
        return value
    return 50


def _sandbox_response(
    sandbox_id: str,
    sandbox_url: str,
    *,
    service: k8s_client.V1Service | None = None,
    required_capacity: int | None = None,
    required_bash_capacity: int | None = None,
    required_broker: bool | None = None,
) -> SandboxResponse:
    # Attest mode, generation and capacity from the same Pod observation,
    # including idempotent create and the AlreadyExists race.
    pod = core_v1.read_namespaced_pod(_pod_name(sandbox_id), K8S_NAMESPACE)
    capacity = _pod_shell_capacity(pod)
    bash_capacity = _pod_bash_capacity(pod)
    if required_bash_capacity is not None and bash_capacity < required_bash_capacity:
        raise HTTPException(status_code=409, detail="Existing sandbox Bash capacity is below the requested value; replacement must be coordinated by the Gateway")
    containers = getattr(getattr(pod, "spec", None), "containers", None) or []
    init_containers = getattr(getattr(pod, "spec", None), "init_containers", None) or []
    sidecar = any(container.name == "lark-cli-broker" for container in containers)
    shim = any(container.name == "lark-cli-shim-init" for container in init_containers)
    sandbox = next((container for container in containers if container.name == "sandbox"), None)
    credentials_mounted = any(mount.mount_path.startswith((LARK_CLI_CONFIG_CONTAINER_PATH, LARK_CLI_DATA_CONTAINER_PATH)) for mount in getattr(sandbox, "volume_mounts", None) or [])
    broker = sidecar if sidecar == shim and not (sidecar and credentials_mounted) else None
    if required_capacity is not None and capacity < required_capacity:
        raise HTTPException(
            status_code=409,
            detail="Existing sandbox shell capacity is below the requested value; replacement must be coordinated by the Gateway",
        )
    if required_broker is not None and broker is not required_broker:
        # Post-build conflicts (idempotent re-create, attestation drift,
        # post-create verification) reach the Gateway through the same 409
        # handling as the pre-build validation, so they must carry the
        # capability-refresh marker too — otherwise a broker-mode deploy
        # change lives out the Gateway's cache TTL instead of re-probing.
        raise HTTPException(
            status_code=409,
            detail="Existing sandbox has an incompatible Lark broker mode; replacement must be coordinated by the Gateway",
            headers={CAPABILITY_REFRESH_HEADER: CAPABILITY_REFRESH_LARK_BROKER},
        )
    metadata = getattr(pod, "metadata", None)
    status = "Terminating" if getattr(metadata, "deletion_timestamp", None) else pod.status.phase or "Unknown"
    # Only coordination requests (create with requirements) reject a
    # Terminating Pod; status/get/list callers pass no requirements and read
    # the phase as data — raising here would fail the whole fleet listing for
    # one terminating Pod (HTTPException escapes their narrower catch clause).
    if (required_capacity is not None or required_bash_capacity is not None or required_broker is not None) and status == "Terminating":
        raise HTTPException(status_code=409, detail="Existing sandbox is still terminating")
    container_statuses = getattr(pod.status, "container_statuses", None) or []
    sandbox_status = next((item for item in container_statuses if item.name == "sandbox"), None)
    waiting = getattr(getattr(sandbox_status, "state", None), "waiting", None)
    crash_looping = getattr(waiting, "reason", None) == "CrashLoopBackOff"
    conditions = getattr(pod.status, "conditions", None) or []
    pod_ready = status == "Running" and not crash_looping and getattr(sandbox_status, "ready", None) is True and any(c.type == "Ready" and c.status == "True" for c in conditions)
    # The URL and binding must come from the same Service read. A Service
    # with the right name can outlive a Pod or point to a different target.
    service_pod_uid = None
    if (
        service is not None
        and not getattr(service.metadata, "deletion_timestamp", None)
        and getattr(service.spec, "selector", None) == {"sandbox-id": sandbox_id}
        and (getattr(service.metadata, "labels", None) or {}).get("app") == "deer-flow-sandbox"
        and (getattr(service.metadata, "labels", None) or {}).get("sandbox-id") == sandbox_id
        and (getattr(metadata, "labels", None) or {}).get("sandbox-id") == sandbox_id
    ):
        binding = (service.metadata.annotations or {}).get(_SERVICE_POD_UID)
        if isinstance(binding, str) and binding and binding == getattr(metadata, "uid", None):
            service_pod_uid = binding
    return SandboxResponse(
        sandbox_id=sandbox_id,
        sandbox_url=sandbox_url,
        status=status,
        sandbox_crash_looping=crash_looping,
        pod_ready=pod_ready,
        service_pod_uid=service_pod_uid,
        max_shell_sessions=capacity,
        max_bash_sessions=bash_capacity,
        container_id=getattr(metadata, "uid", None),
        lark_cli_broker=broker,
    )


# ── API endpoints ────────────────────────────────────────────────────────


@app.get("/health")
async def health():
    """Provisioner health check."""
    return {"status": "ok"}


@app.get("/api/capabilities")
async def capabilities():
    """Report provisioner-side capabilities the Gateway cannot infer statically.

    ``lark_cli_init_image`` / ``lark_cli_broker_image`` reflect whether a lark-cli
    init image (Pattern A) / broker image (Pattern B) is configured, which the
    Gateway surfaces as the Lark integration sandbox-runtime readiness signal so a
    green UI can't hide a chat-time ``command not found``.
    """
    return {
        "lark_cli_init_image": bool(LARK_CLI_INIT_IMAGE),
        "lark_cli_broker_image": bool(LARK_CLI_BROKER_IMAGE),
    }


@app.post("/api/sandboxes", response_model=SandboxResponse)
def create_sandbox(req: CreateSandboxRequest):
    """Create a sandbox Pod + Service for *sandbox_id*.

    If the sandbox already exists, returns the existing information
    (idempotent).
    """
    sandbox_id = req.sandbox_id
    thread_id = req.thread_id or sandbox_id
    user_id = req.user_id
    include_legacy_skills = req.include_legacy_skills
    skills_container_path = _normalize_skills_container_path(req.skills_container_path)
    provision_lark_cli_runtime = req.provision_lark_cli_runtime
    provision_lark_cli_broker = req.provision_lark_cli_broker
    max_shell_sessions = req.max_shell_sessions
    max_bash_sessions = req.max_bash_sessions
    _validate_lark_provisioning_request(provision_lark_cli_runtime, provision_lark_cli_broker)
    required_broker = provision_lark_cli_broker if provision_lark_cli_runtime or provision_lark_cli_broker else None

    logger.info(
        "Received request to create sandbox '%s' for thread '%s' user '%s' include_legacy_skills=%s skills_container_path=%s provision_lark_cli_runtime=%s provision_lark_cli_broker=%s max_shell_sessions=%s",
        sandbox_id,
        thread_id,
        user_id,
        include_legacy_skills,
        skills_container_path,
        _lark_cli_runtime_enabled(provision_lark_cli_runtime),
        _lark_cli_broker_enabled(provision_lark_cli_broker),
        max_shell_sessions,
    )

    # ── Fast path: sandbox already exists ────────────────────────────
    endpoint = _read_service_endpoint(sandbox_id, tolerate_read_errors=True)
    if endpoint is not None:
        service, sandbox_url = endpoint
        try:
            response = _sandbox_response(
                sandbox_id,
                sandbox_url,
                service=service,
                required_capacity=max_shell_sessions,
                required_bash_capacity=max_bash_sessions,
                required_broker=required_broker,
            )
        except (ApiException, RuntimeError) as exc:
            # A Service can outlive its old Pod during asynchronous replacement.
            # Only a confirmed missing Pod may fall through to creation.
            if not isinstance(exc, ApiException) or exc.status != 404:
                raise HTTPException(status_code=500, detail=f"Could not verify existing sandbox shell capacity: {_api_error_reason(exc)}") from exc
        else:
            # Report Running only after the mark lands: a concurrent creator's
            # rollback checks the mark, or fails its resourceVersion
            # precondition, instead of deleting a Pod this caller was told is
            # ready. The capacity check inside _sandbox_response only rejects a
            # terminating Pod when requirements are sent; a create must never
            # report Running for one, with or without requirements.
            if response.status == "Terminating":
                raise HTTPException(status_code=409, detail="Existing sandbox is still terminating")
            _adopt_attested_pod(sandbox_id, response)
            return response

    # ── Sweep leftovers from earlier failed creates ─────────────────
    _sweep_orphaned_pods(exclude_sandbox_id=sandbox_id)

    # ── Create Pod ───────────────────────────────────────────────────
    pod_created = False
    created_pod_uid: str | None = None
    try:
        created_pod = core_v1.create_namespaced_pod(
            K8S_NAMESPACE,
            _build_pod(
                sandbox_id,
                thread_id,
                user_id=user_id,
                extra_mounts=req.extra_mounts,
                skills_container_path=skills_container_path,
                provision_lark_cli_runtime=provision_lark_cli_runtime,
                provision_lark_cli_broker=provision_lark_cli_broker,
                max_shell_sessions=max_shell_sessions,
                max_bash_sessions=max_bash_sessions,
                environment=req.environment,
            ),
        )
        pod_created = True
        created_pod_uid = getattr(getattr(created_pod, "metadata", None), "uid", None)
        logger.info(f"Created Pod {_pod_name(sandbox_id)}")
    except ApiException as exc:
        if exc.status != 409:  # 409 = AlreadyExists
            raise HTTPException(status_code=500, detail=f"Pod creation failed: {_api_error_reason(exc)}")

    # ── Create Service ───────────────────────────────────────────────
    try:
        core_v1.create_namespaced_service(K8S_NAMESPACE, _build_service(sandbox_id, pod_uid=created_pod_uid))
        logger.info(f"Created Service {_svc_name(sandbox_id)}")
    except ApiException as exc:
        if exc.status != 409:
            # Roll back only the Pod this request created, and only once the
            # Service is confirmed absent. On a 409 Pod race the Pod belongs
            # to the concurrent creator, and a Service write that errored may
            # still have committed; deleting either would tear down a sandbox
            # another Gateway is waiting on or already using.
            if pod_created and _service_confirmed_absent(sandbox_id):
                _delete_pod_unless_adopted(sandbox_id, expected_uid=created_pod_uid)
            raise HTTPException(status_code=500, detail=f"Service creation failed: {_api_error_reason(exc)}")

    if not pod_created:
        # Pre-adopt before the URL wait so a concurrent creator's rollback
        # cannot delete the Pod during it; the final response read still
        # attests and marks the Pod.
        _pre_adopt_racing_pod(sandbox_id)

    # ── Wait until the Service has a usable access URL ───────────────
    for _ in range(20):
        endpoint = _read_service_endpoint(sandbox_id, tolerate_read_errors=True)
        if endpoint is not None:
            service, sandbox_url = endpoint
            break
        time.sleep(0.5)
    else:
        raise HTTPException(status_code=500, detail="Service access URL was not available in time")

    # A concurrent creator can win the 409 race with a lower-capacity Pod.
    # Never claim that the requested value was applied without reading it back.
    try:
        response = _sandbox_response(
            sandbox_id,
            sandbox_url,
            service=service,
            required_capacity=max_shell_sessions,
            required_bash_capacity=max_bash_sessions,
            required_broker=required_broker,
        )
    except (ApiException, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=f"Could not verify created sandbox shell capacity: {_api_error_reason(exc)}") from exc

    if response.status == "Terminating":
        raise HTTPException(status_code=409, detail="Existing sandbox is still terminating")
    if not pod_created or response.container_id != created_pod_uid:
        # A Pod this request did not create (it lost the 409 race, or its own
        # Pod was replaced) is marked before reporting Running.
        _adopt_attested_pod(sandbox_id, response)
    return response


@app.delete("/api/sandboxes/{sandbox_id}")
def destroy_sandbox(sandbox_id: str = Path(pattern=SAFE_SANDBOX_ID_PATTERN)):
    """Destroy a sandbox Pod + Service."""
    errors: list[str] = []

    # Delete Service
    try:
        core_v1.delete_namespaced_service(_svc_name(sandbox_id), K8S_NAMESPACE)
        logger.info(f"Deleted Service {_svc_name(sandbox_id)}")
    except ApiException as exc:
        if exc.status != 404:
            errors.append(f"service: {_api_error_reason(exc)}")

    # Delete Pod
    try:
        core_v1.delete_namespaced_pod(_pod_name(sandbox_id), K8S_NAMESPACE)
        logger.info(f"Deleted Pod {_pod_name(sandbox_id)}")
    except ApiException as exc:
        if exc.status != 404:
            errors.append(f"pod: {_api_error_reason(exc)}")

    if errors:
        raise HTTPException(status_code=500, detail=f"Partial cleanup: {', '.join(errors)}")

    return {"ok": True, "sandbox_id": sandbox_id}


@app.delete("/api/sandboxes/{sandbox_id}/recovery")
def destroy_sandbox_generation(sandbox_id: str = Path(pattern=SAFE_SANDBOX_ID_PATTERN), pod_uid: str = Query(min_length=1)):
    """Delete the expected Pod and the Service created for that generation."""
    try:
        pod = core_v1.read_namespaced_pod(_pod_name(sandbox_id), K8S_NAMESPACE)
    except ApiException as exc:
        if exc.status != 404:
            raise HTTPException(status_code=500, detail="Could not verify sandbox Pod") from exc
    else:
        if pod.metadata.uid != pod_uid:
            raise HTTPException(status_code=409, detail="Sandbox Pod generation changed")

    try:
        service = core_v1.read_namespaced_service(_svc_name(sandbox_id), K8S_NAMESPACE)
    except ApiException as exc:
        if exc.status != 404:
            raise HTTPException(status_code=500, detail="Could not verify sandbox Service") from exc
    else:
        metadata = service.metadata
        if (metadata.annotations or {}).get(_SERVICE_POD_UID) == pod_uid:
            if not metadata.uid:
                raise HTTPException(status_code=409, detail="Sandbox Service identity is unverified")
            try:
                core_v1.delete_namespaced_service(
                    _svc_name(sandbox_id),
                    K8S_NAMESPACE,
                    body=k8s_client.V1DeleteOptions(preconditions=k8s_client.V1Preconditions(uid=metadata.uid, resource_version=metadata.resource_version)),
                )
            except ApiException as exc:
                if exc.status == 409:
                    raise HTTPException(status_code=409, detail="Sandbox Service generation changed") from exc
                if exc.status != 404:
                    raise HTTPException(status_code=500, detail="Could not remove sandbox Service") from exc

    try:
        core_v1.delete_namespaced_pod(
            _pod_name(sandbox_id),
            K8S_NAMESPACE,
            body=k8s_client.V1DeleteOptions(preconditions=k8s_client.V1Preconditions(uid=pod_uid)),
        )
    except ApiException as exc:
        if exc.status == 409:
            raise HTTPException(status_code=409, detail="Sandbox Pod generation changed") from exc
        if exc.status != 404:
            raise HTTPException(status_code=500, detail="Could not remove sandbox Pod") from exc
    return {"ok": True, "sandbox_id": sandbox_id}


@app.get("/api/sandboxes/{sandbox_id}/presence", response_model=SandboxPresenceResponse)
def sandbox_presence(sandbox_id: str = Path(pattern=SAFE_SANDBOX_ID_PATTERN)):
    """Attest Pod presence even while its Service is missing or unready."""
    try:
        pod = core_v1.read_namespaced_pod(_pod_name(sandbox_id), K8S_NAMESPACE)
    except ApiException as exc:
        if exc.status != 404:
            raise HTTPException(status_code=500, detail=f"Failed to check Pod presence: {_api_error_reason(exc)}") from exc
        return SandboxPresenceResponse(sandbox_id=sandbox_id, exists=False)
    return SandboxPresenceResponse(
        sandbox_id=sandbox_id,
        exists=True,
        container_id=getattr(getattr(pod, "metadata", None), "uid", None),
    )


@app.get("/api/sandboxes/{sandbox_id}", response_model=SandboxResponse)
def get_sandbox(sandbox_id: str = Path(pattern=SAFE_SANDBOX_ID_PATTERN)):
    """Return current status and URL for a sandbox."""
    try:
        endpoint = _read_service_endpoint(sandbox_id)
        if endpoint is None:
            raise HTTPException(status_code=404, detail=f"Sandbox '{sandbox_id}' not found")
        service, sandbox_url = endpoint
        return _sandbox_response(sandbox_id, sandbox_url, service=service)
    except ApiException as exc:
        # A Service can outlive its Pod. Only a Kubernetes 404 means that
        # one of them is missing. The presence route checks the Pod alone.
        if exc.status != 404:
            raise
        raise HTTPException(status_code=404, detail=f"Sandbox '{sandbox_id}' not found") from exc


@app.get("/api/sandboxes")
def list_sandboxes():
    """List every sandbox currently managed in the namespace."""
    try:
        services = core_v1.list_namespaced_service(
            K8S_NAMESPACE,
            label_selector="app=deer-flow-sandbox",
        )
    except ApiException as exc:
        logger.warning("Failed to list services: %s", _api_error_reason(exc))
        raise ListingError(
            error_code="service_list_failed",
            detail=f"Failed to list services: {_api_error_reason(exc)}",
        ) from exc

    sandboxes: list[SandboxResponse] = []
    for svc in services.items:
        sid = (svc.metadata.labels or {}).get("sandbox-id")
        if not sid:
            name = getattr(svc.metadata, "name", "<unknown>")
            logger.warning("Sandbox Service %s has no sandbox-id label", name)
            raise ListingError(
                error_code="service_missing_sandbox_id",
                detail=f"Sandbox Service {name} has no sandbox-id label",
            )
        if not _SAFE_SANDBOX_ID_RE.fullmatch(sid):
            name = getattr(svc.metadata, "name", "<unknown>")
            logger.warning("Sandbox Service %s has an invalid sandbox-id label: %r", name, sid)
            raise ListingError(
                error_code="pod_metadata_invalid",
                detail=f"Sandbox Service {name} has an invalid sandbox-id label",
            )
        sandbox_url = _url_from_service(svc, sid)
        if not sandbox_url:
            logger.warning("Sandbox Service for %s has no usable endpoint", sid)
            raise ListingError(
                error_code="service_without_endpoint",
                detail=f"Sandbox Service for {sid} has no usable endpoint",
                sandbox_id=sid,
            )
        try:
            response = _sandbox_response(sid, sandbox_url, service=svc)
        except ApiException as exc:
            if exc.status == 404:
                # The Service outlived its Pod: that Pod is confirmed absent.
                continue
            logger.warning("Failed to inspect sandbox %s: %s", sid, _api_error_reason(exc))
            raise ListingError(
                error_code="pod_inspect_failed",
                detail=f"Failed to inspect sandbox {sid}: {_api_error_reason(exc)}",
                sandbox_id=sid,
            ) from exc
        except RuntimeError as exc:
            logger.warning("Failed to inspect sandbox %s: %s", sid, exc)
            raise ListingError(
                error_code="pod_metadata_invalid",
                detail=f"Failed to inspect sandbox {sid}: {exc}",
                sandbox_id=sid,
            ) from exc
        sandboxes.append(response)

    return {"sandboxes": sandboxes, "count": len(sandboxes)}
