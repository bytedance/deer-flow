"""Local container backend for sandbox provisioning.

Manages sandbox containers using Docker or Apple Container on the local machine.
Handles container lifecycle, port allocation, and cross-process container discovery.
"""

from __future__ import annotations

import csv
import hashlib
import ipaddress
import json
import logging
import os
import platform
import posixpath
import re
import secrets
import shlex
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from deerflow.utils.network import get_free_port, release_port

from .backend import InstanceProbe, SandboxBackend, compare_generation, probe_endpoint, wait_for_sandbox_ready
from .network_proxy import RELAY_AUTH_HEADER, RELAY_TOKEN_ENV
from .sandbox_info import SandboxInfo, apple_launch_generation

if TYPE_CHECKING:
    from .quarantine import DockerTeardownTarget

logger = logging.getLogger(__name__)

_AIO_DEFAULT_MAX_SHELL_SESSIONS = 10
_APPLE_GENERATION_LABEL = "deerflow.generation"
_START_TOKEN_LABEL = "deerflow.start_token"


@dataclass(frozen=True)
class _AppleContainerInspection:
    generation: str | None
    state: str | None
    host_port: int | None

    @classmethod
    def from_entry(cls, entry: dict) -> _AppleContainerInspection:
        # _inspect_container_entries has verified configuration.id against the requested name.
        config = entry["configuration"]
        labels = config.get("labels")
        token = labels.get(_APPLE_GENERATION_LABEL) if isinstance(labels, dict) else None
        status = entry.get("status")
        state = status.get("state") if isinstance(status, dict) else status  # Apple 1.x / 0.x
        ports: set[int] = set()
        bindings = config.get("publishedPorts")
        for binding in bindings if isinstance(bindings, list) else []:
            if not isinstance(binding, dict) or binding.get("proto") != "tcp":
                continue
            guest = binding.get("containerPort")
            host = binding.get("hostPort")
            count = binding.get("count", 1)
            if not all(type(n) is int and 0 < n <= 65535 for n in (guest, host, count)):
                continue
            offset = 8080 - guest
            if 0 <= offset < count and max(host, guest) + count - 1 <= 65535:
                ports.add(host + offset)
        return cls(apple_launch_generation(token), state, ports.pop() if len(ports) == 1 else None)


def _parse_bash_capacity(config: dict) -> int:
    value = _extract_container_environment(config, "AIO_BASH_MAX_SESSIONS")
    try:
        return max(0, int(value)) if value is not None else 50
    except (TypeError, ValueError):
        return 0


class _ExistingRestrictedSandbox(RuntimeError):
    def __init__(self, info: SandboxInfo):
        super().__init__(f"restricted sandbox {info.sandbox_id} already exists")
        self.info = info


@dataclass(eq=False)
class _RestrictedProxyState:
    """Track this call's proxy boundary, also identifying its cleanup entry."""

    proxy_may_exist: bool = False


@dataclass(eq=False)
class _UncertainStart:
    """Identify an open-mode port whose container start outcome is unknown.

    ``start_token`` is also written to the container as a label, so a later
    attempt can prove a leftover came from this exact start rather than from
    an older or newer generation of the same sandbox.
    """

    start_token: str = field(default_factory=lambda: secrets.token_hex(16))


@dataclass(frozen=True)
class _ContainerInspection:
    created_at: float
    host_port: int | None
    labels: dict[str, str]
    image: str
    networks: frozenset[str]
    relay_token: str | None = None
    max_shell_sessions: int | None = None
    max_bash_sessions: int | None = None
    container_id: str | None = None


@dataclass(frozen=True)
class _NetworkInspection:
    driver: str
    internal: bool
    labels: dict[str, str]
    options: dict[str, str]
    network_id: str | None = None


def _parse_docker_timestamp(raw: str) -> float:
    """Parse Docker's ISO 8601 timestamp into a Unix epoch float.

    Docker returns timestamps with nanosecond precision and a trailing ``Z``
    (e.g. ``2026-04-08T01:22:50.123456789Z``).  Python's ``fromisoformat``
    accepts at most microseconds and (pre-3.11) does not accept ``Z``, so the
    string is normalized before parsing.  Returns ``0.0`` on empty input or
    parse failure so callers can use ``0.0`` as a sentinel for "unknown age".
    """
    if not raw:
        return 0.0
    try:
        s = raw.strip()
        if "." in s:
            dot_pos = s.index(".")
            tz_start = dot_pos + 1
            while tz_start < len(s) and s[tz_start].isdigit():
                tz_start += 1
            frac = s[dot_pos + 1 : tz_start][:6]  # truncate to microseconds
            tz_suffix = s[tz_start:]
            s = s[: dot_pos + 1] + frac + tz_suffix
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except (ValueError, TypeError) as e:
        logger.debug(f"Could not parse docker timestamp {raw!r}: {e}")
        return 0.0


def _extract_host_port(inspect_entry: dict, container_port: int, *, include_stopped: bool = False) -> int | None:
    """Extract the host port mapped to ``container_port/tcp`` from a docker inspect entry.

    Returns None if the container has no port mapping for that port. Teardown
    may use configured bindings after Docker clears a stopped container's
    active mappings; ordinary discovery still requires an active mapping.
    """
    try:
        ports = (inspect_entry.get("NetworkSettings") or {}).get("Ports") or {}
        bindings = ports.get(f"{container_port}/tcp") or []
        if not bindings and include_stopped:
            ports = (inspect_entry.get("HostConfig") or {}).get("PortBindings") or {}
            bindings = ports.get(f"{container_port}/tcp") or []
        if bindings:
            host_port = bindings[0].get("HostPort")
            if host_port:
                parsed = int(host_port)
                return parsed if 0 < parsed <= 65535 else None
    except (ValueError, TypeError, AttributeError):
        pass
    return None


def _extract_container_environment(config: dict, name: str) -> str | None:
    """Read one exact environment value from Docker inspect data."""
    prefix = f"{name}="
    for item in config.get("Env") or []:
        if isinstance(item, str) and item.startswith(prefix):
            value = item[len(prefix) :]
            return value or None
    return None


def _format_container_mount(runtime: str, host_path: str, container_path: str, read_only: bool) -> list[str]:
    """Format a bind-mount argument for the selected runtime.

    Docker's ``-v host:container`` syntax is ambiguous for Windows drive-letter
    paths like ``D:/...`` because ``:`` is both the drive separator and the
    volume separator. Use ``--mount type=bind,...`` for Docker to avoid that
    parsing ambiguity. Apple Container keeps using ``-v``.
    """
    if runtime == "docker":
        mount_spec = f"type=bind,src={host_path},dst={container_path}"
        if read_only:
            mount_spec += ",readonly"
        return ["--mount", mount_spec]

    mount_spec = f"{host_path}:{container_path}"
    if read_only:
        mount_spec += ":ro"
    return ["-v", mount_spec]


def _redact_container_command_for_log(cmd: list[str]) -> list[str]:
    """Return a Docker/Container command with environment values redacted."""
    redacted: list[str] = []
    redact_next_env = False

    for arg in cmd:
        if redact_next_env:
            if "=" in arg:
                key = arg.split("=", 1)[0]
                redacted.append(f"{key}=<redacted>" if key else "<redacted>")
            else:
                redacted.append(arg)
            redact_next_env = False
            continue

        if arg in {"-e", "--env"}:
            redacted.append(arg)
            redact_next_env = True
            continue

        if arg.startswith("--env="):
            value = arg.removeprefix("--env=")
            if "=" in value:
                key = value.split("=", 1)[0]
                redacted.append(f"--env={key}=<redacted>" if key else "--env=<redacted>")
            else:
                redacted.append(arg)
            continue

        redacted.append(arg)

    return redacted


def _format_container_command_for_log(cmd: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(cmd)
    return shlex.join(cmd)


def _normalize_sandbox_host(host: str) -> str:
    return host.strip().lower()


def _is_ipv6_loopback_sandbox_host(host: str) -> bool:
    return _normalize_sandbox_host(host) in {"::1", "[::1]"}


def _is_loopback_sandbox_host(host: str) -> bool:
    return _normalize_sandbox_host(host) in {"", "localhost", "127.0.0.1", "::1", "[::1]"}


def _is_ip_bind_spec(value: str) -> bool:
    """Return True when ``value`` (bare or bracketed) is an IP literal."""
    inner = value.strip()
    if inner.startswith("[") and inner.endswith("]"):
        inner = inner[1:-1]
    try:
        ipaddress.ip_address(inner)
        return True
    except ValueError:
        return False


def _normalize_docker_bind_spec(value: str) -> str:
    """Bracket bare IPv6 literals for Docker's ``-p`` publish syntax.

    Docker requires the host part of a publish spec to be a bracketed IPv6
    literal (``[fd00::1]:port:8080``), but operators writing the bind override
    naturally give the bare address. Raw and already-bracketed IPv6 forms are
    normalized; IPv4 addresses and hostnames pass through unchanged.
    """
    candidate = value.strip()
    inner = candidate
    if candidate.startswith("[") and candidate.endswith("]"):
        inner = candidate[1:-1]
    try:
        if ipaddress.ip_address(inner).version == 6:
            return f"[{inner}]"
    except ValueError:
        pass
    return candidate


# Fallback gateway of Docker's default bridge network (docker0). Used when the
# daemon cannot be queried (see _docker_bridge_gateway_ip) so non-loopback
# sandbox deployments still get a host-only bind instead of 0.0.0.0.
_DOCKER_BRIDGE_GATEWAY_FALLBACK = "172.17.0.1"

# Hardening defaults for sandbox containers. The sandbox executes untrusted,
# model-authored code, so containers get bounded resources by default; every
# value can be tuned or disabled through the corresponding DEER_FLOW_SANDBOX_*
# environment variable (see _start_container).
_DEFAULT_SANDBOX_MEMORY = "2g"
_DEFAULT_SANDBOX_CPUS = "2"
_DEFAULT_SANDBOX_PIDS_LIMIT = "512"
_NETWORK_PROXY_CONTAINER_SCRIPT = "/tmp/deerflow-network-proxy.py"
_NETWORK_POLICY_DIGEST_LABEL = "deerflow.network_policy_digest"
_NETWORK_GATEWAY_MODE_IPV4 = "com.docker.network.bridge.gateway_mode_ipv4"
_NETWORK_GATEWAY_MODE_IPV6 = "com.docker.network.bridge.gateway_mode_ipv6"
_NETWORK_ENABLE_ICC = "com.docker.network.bridge.enable_icc"


def _docker_bridge_gateway_ip() -> str | None:
    """Return the gateway IPv4 of Docker's default bridge network, or None.

    The gateway is discovered from the daemon (``docker network inspect
    bridge``) because the address is deployment-specific: daemons with a
    custom ``bip`` or rootless/multi-network setups do not use 172.17.0.1.
    Any failure (docker missing, daemon down, unparsable or non-IPv4 output)
    returns None so the caller can fall back to the well-known default.
    """
    try:
        result = subprocess.run(
            [
                "docker",
                "network",
                "inspect",
                "bridge",
                "--format",
                "{{(index .IPAM.Config 0).Gateway}}",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.debug(f"Could not query Docker bridge gateway: {e}")
        return None
    if result.returncode != 0:
        logger.debug(f"docker network inspect bridge failed: {(result.stderr or '').strip()}")
        return None
    candidate = (result.stdout or "").strip()
    try:
        if ipaddress.ip_address(candidate).version != 4:
            return None
    except ValueError:
        return None
    return candidate


_DOCKER_SERVER_OS_UNSET = object()
_DOCKER_SERVER_OS: object = _DOCKER_SERVER_OS_UNSET


def _docker_server_operating_system() -> str | None:
    """Query and cache the Docker daemon's OperatingSystem string.

    Transient probe failures are not cached so subsequent calls can retry.
    """
    global _DOCKER_SERVER_OS
    if _DOCKER_SERVER_OS is not _DOCKER_SERVER_OS_UNSET:
        return _DOCKER_SERVER_OS if isinstance(_DOCKER_SERVER_OS, str) else None
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{json .OperatingSystem}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("Could not identify the Docker server platform; assuming non-Desktop: %s", exc)
        return None
    if result.returncode != 0:
        logger.warning("Could not identify the Docker server platform; assuming non-Desktop: %s", (result.stderr or "").strip())
        return None
    raw = (result.stdout or "").strip()
    try:
        operating_system = json.loads(raw)
    except json.JSONDecodeError:
        operating_system = raw
    normalized = operating_system if isinstance(operating_system, str) else None
    _DOCKER_SERVER_OS = normalized
    return normalized


def _docker_server_is_desktop() -> bool:
    """Detect Desktop from the daemon, including a Linux DooD Gateway."""
    operating_system = _docker_server_operating_system()
    return isinstance(operating_system, str) and "docker desktop" in operating_system.lower()


def _docker_server_uses_loopback_bind() -> bool:
    """Detect Docker daemons (Docker Desktop, OrbStack) that forward host.docker.internal to host loopback."""
    if _docker_server_is_desktop():
        return True
    operating_system = _docker_server_operating_system()
    return isinstance(operating_system, str) and "orbstack" in operating_system.lower()


def _clear_docker_desktop_cache() -> None:
    global _DOCKER_SERVER_OS
    _DOCKER_SERVER_OS = _DOCKER_SERVER_OS_UNSET


_docker_server_is_desktop.cache_clear = _clear_docker_desktop_cache  # type: ignore[attr-defined]
_docker_server_uses_loopback_bind.cache_clear = _clear_docker_desktop_cache  # type: ignore[attr-defined]


def _resolve_docker_bind_host(sandbox_host: str | None = None, bind_host: str | None = None) -> str:
    """Choose the host interface for legacy Docker ``-p`` sandbox publishing.

    Bare-metal/local runs talk to sandboxes through localhost and bind to
    127.0.0.1, so the sandbox HTTP API (which has no authentication — anyone
    who can reach it gets arbitrary shell execution) is never exposed on
    other host interfaces.

    Non-loopback sandbox hosts (typically Docker-outside-of-Docker via
    ``host.docker.internal``) used to bind 0.0.0.0, which published the
    unauthenticated exec API on every interface of the host. They now bind
    the address the sandbox host itself resolves to: ``host.docker.internal``
    follows the daemon's ``host-gateway-ip`` mapping (customizable, possibly
    IPv6), so resolving it yields exactly where the gateway will connect —
    the published port and the advertised sandbox URL always match. On
    Docker Desktop and OrbStack, resolving ``host.docker.internal`` yields an
    internal VM gateway address that the host OS cannot bind, so Desktop
    daemons default to host loopback (127.0.0.1) for ``host.docker.internal``;
    they forward ``host.docker.internal`` to host loopback automatically. Custom non-loopback
    sandbox hosts on Desktop daemons continue to bind their resolved address.
    Only when resolution fails does the
    default bridge gateway serve as a best-effort fallback (with a warning).
    Operators that genuinely need the old broad bind (e.g. remote clients
    connecting to the sandbox API directly) can restore it with
    ``DEER_FLOW_SANDBOX_BIND_HOST=0.0.0.0`` — that re-exposes an
    unauthenticated shell endpoint and should be paired with an external
    firewall. When operators choose an IPv6 loopback sandbox host, bind
    Docker to IPv6 loopback as well so the advertised sandbox URL and
    published socket use the same address family.
    """
    explicit_bind = bind_host if bind_host is not None else os.environ.get("DEER_FLOW_SANDBOX_BIND_HOST", "").strip()
    if explicit_bind:
        explicit_bind = _normalize_docker_bind_spec(explicit_bind)
        if explicit_bind and not _is_ip_bind_spec(explicit_bind):
            # -p requires an IP literal as the host part; Docker rejects a
            # hostname there, which would prevent every sandbox from
            # starting. Resolve hostname overrides to the address the daemon
            # actually maps (e.g. host.docker.internal -> host-gateway-ip).
            resolved = _resolve_sandbox_host_address(explicit_bind)
            if resolved is None:
                raise RuntimeError(
                    f"DEER_FLOW_SANDBOX_BIND_HOST={explicit_bind!r} is not an IP literal and could not be resolved; "
                    "Docker publish specs require an IP address as the host part. "
                    "Set an IPv4/IPv6 literal (bare or bracketed) or a resolvable hostname."
                )
            explicit_bind = resolved
        if explicit_bind:
            logger.debug("Docker sandbox bind: %s (explicit bind host override)", explicit_bind)
            return explicit_bind

    host = sandbox_host if sandbox_host is not None else os.environ.get("DEER_FLOW_SANDBOX_HOST", "localhost")
    if _is_ipv6_loopback_sandbox_host(host):
        logger.debug("Docker sandbox bind: [::1] (IPv6 loopback sandbox host)")
        return "[::1]"
    if _is_loopback_sandbox_host(host):
        logger.debug("Docker sandbox bind: 127.0.0.1 (loopback default)")
        return "127.0.0.1"

    if _docker_server_uses_loopback_bind() and host.strip().rstrip(".").lower() in (
        "host.docker.internal",
        "gateway.docker.internal",
        "docker.for.mac.host.internal",
        "docker.for.mac.localhost",
        "docker.for.win.host.internal",
        "docker.for.win.localhost",
    ):
        logger.debug("Docker sandbox bind: 127.0.0.1 (Desktop daemon host loopback)")
        return "127.0.0.1"

    resolved = _resolve_sandbox_host_address(host)
    if resolved:
        logger.debug(
            "Docker sandbox bind: %s (resolved from sandbox host %r, follows the daemon host-gateway mapping)",
            resolved,
            host,
        )
        return resolved

    # Resolution failed (unusual — e.g. a custom hostname with no DNS entry
    # yet). Fall back to the default bridge gateway so non-loopback setups
    # still get a host-only bind, and tell the operator to set the explicit
    # override when their host-gateway-ip is customized or IPv6.
    gateway = _docker_bridge_gateway_ip() or _DOCKER_BRIDGE_GATEWAY_FALLBACK
    logger.warning(
        "Could not resolve sandbox host %r for the Docker bind; falling back to the default bridge gateway %s. If the daemon's host-gateway-ip is customized or IPv6, set DEER_FLOW_SANDBOX_BIND_HOST to that address explicitly.",
        host,
        gateway,
    )
    return gateway


def _env_flag_enabled(name: str) -> bool:
    """Return True when environment variable ``name`` holds an affirmative value."""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_flag_disabled(name: str) -> bool:
    """Return True when ``name`` is explicitly set to a negative value.

    For flags whose behavior defaults to ON, only an explicit opt-out
    (``0``/``false``/``no``/``off``) counts as disabled; any other value,
    including unset, keeps the default.
    """
    return os.environ.get(name, "").strip().lower() in {"0", "false", "no", "off"}


def _strip_ipv6_brackets(value: str) -> str:
    """Return ``value`` without IPv6 URL-style brackets, if any."""
    inner = value.strip()
    if inner.startswith("[") and inner.endswith("]"):
        return inner[1:-1]
    return inner


def _normalize_sandbox_host_for_url(host: str) -> str:
    """Bracket IPv6 literals exactly once for a URL authority (``host:port``).

    ``http://fd00::1:8080`` is malformed — the URL authority form requires
    brackets around IPv6 (``http://[fd00::1]:8080``), while operators (and
    DEER_FLOW_SANDBOX_HOST) may carry the address in either bare or
    bracketed form. Strip first, re-bracket once, so both inputs produce the
    same URL; IPv4 addresses and hostnames pass through unchanged.
    """
    inner = _strip_ipv6_brackets(host)
    try:
        if ipaddress.ip_address(inner).version == 6:
            return f"[{inner}]"
    except ValueError:
        pass
    return inner


def _resolve_sandbox_host_address(host: str) -> str | None:
    """Resolve ``host`` to the bind spec Docker should publish sandboxes on.

    ``host.docker.internal`` resolves to whatever the daemon's
    ``host-gateway-ip`` maps it to (customizable and possibly IPv6), so the
    address the gateway will actually *connect* to is exactly this
    resolution — binding it keeps the published port and the advertised
    sandbox URL on the same address instead of guessing the default bridge
    IPv4. IPv6 results are bracketed for Docker's ``-p`` syntax. Returns
    None when the name cannot be resolved.
    """
    # getaddrinfo takes the bare form; a bracketed IPv6 literal (legal in
    # DEER_FLOW_SANDBOX_HOST) would fail to resolve and silently fall back
    # to the IPv4 bridge gateway, splitting the bind from the URL address.
    lookup = _strip_ipv6_brackets(host)
    try:
        infos = socket.getaddrinfo(lookup, None)
    except OSError as e:
        logger.debug(f"Could not resolve sandbox host {host!r}: {e}")
        return None
    for family, _, _, _, sockaddr in infos:
        ip = sockaddr[0]
        if family == socket.AF_INET6:
            # Drop any zone id (%eth0) — Docker bind specs do not accept it.
            ip = ip.split("%", 1)[0]
            if ip in ("::",):
                continue
            return f"[{ip}]"
        if family == socket.AF_INET and ip not in ("0.0.0.0",):
            return ip
    return None


def _effective_docker_network_target(raw: str) -> str:
    r"""Return the network Docker will actually attach to for ``--network raw``.

    Mirrors Docker CLI's parser (opts/network.go): a value without ``=`` is
    the short syntax — the whole value is a network name or ID. A value with
    ``=`` is the long syntax — a CSV of ``key=value`` fields in any order
    (``name=``, ``alias=``, ``ip=``, ``ip6=``, ``mac-address=``,
    ``link-local-ip=``, ``driver-opt=``, ``gw-priority=``) — and the network
    is the value of the ``name=`` field, with the last occurrence winning
    and fields lowercased, exactly as Docker does it.

    Validation must run on this effective value: neither ``name=host`` nor
    ``gw-priority=0,name=host`` reads as the bare word ``host``, but both
    attach the host network namespace all the same, silently voiding the
    port publish. A long-syntax value with no ``name=`` field cannot name a
    network at all (Docker rejects it as well), so the raw value is returned
    and falls through the checks harmlessly.
    """
    value = raw.strip()
    if "=" not in value:
        return value.lower()
    target = ""
    for part in next(csv.reader([value])):
        key, _, val = part.partition("=")
        key = key.strip().lower()
        val = val.strip().lower()  # Docker lowercases the whole field as well
        if key == "name":
            target = val  # last name= wins, mirroring the loop in network.go
    return target or value.lower()


def _docker_resource_limit(env_name: str, default: str) -> str | None:
    """Resolve a Docker resource limit from the environment with a safe default.

    Unset/empty keeps the secure default; ``0`` or ``none`` disables the limit
    entirely (escape hatch for hosts where the default breaks a workload);
    any other value is passed through verbatim so operators can tune it.
    """
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip()
    if value.lower() in {"0", "none"}:
        return None
    return value


# Docker's missing-resource scaffolding drifted in case across CLI releases:
# v28 printed "Error: No such object: <name>" while v29 lowercases the
# client-side form to "error: no such object: <name>". The daemon-side wrapper
# ("Error response from daemon: ") is stable but normalized here as well.
# Match the fixed scaffolding case-insensitively while capturing the resource
# name for a byte-exact comparison, so Docker context names and unrelated
# runtime failures containing "container"/"not found" can never pass.
_DOCKER_NO_SUCH_CONTAINER_RE = re.compile(
    r"(?:error(?: response from daemon)?: )?no such (?:object|container): (?P<name>.+)",
    re.IGNORECASE,
)
_DOCKER_NO_SUCH_NETWORK_RE = re.compile(
    r"(?:error(?: response from daemon)?: )?(?:no such network: (?P<named>.+)|network (?P<embedded>.+) not found)(?:\nexit status 1)?",
    re.IGNORECASE,
)


def _is_no_such_container_error(stderr: str, container_name: str) -> bool:
    """Return True only when stderr definitively says the container does not exist.

    Match the complete resource error and exact target, rather than searching
    for "container" / "not found": Docker context names and runtime failures
    can contain both. The Docker scaffolding is compared case-insensitively
    (CLI v29 lowercases it) while the container name stays byte-exact.
    Apple Container's missing-resource error must identify this container too;
    its logical name is not proof of another missing file.
    """
    message = (stderr or "").strip()
    docker_match = _DOCKER_NO_SUCH_CONTAINER_RE.fullmatch(message)
    if docker_match is not None and docker_match["name"] == container_name:
        return True
    apple_errors = {
        f"Error: container not found: {container_name}",
        f'Error: notFound: "container not found: {container_name}"',
        f'notFound: "container not found: {container_name}"',
        # Preserve the older generic response only for the exact quoted target.
        f'Error: not found: "{container_name}"',
    }
    return message in apple_errors


def _is_no_such_network_error(stderr: str, network_name: str) -> bool:
    """Accept Docker's complete missing-network response for this exact name.

    Same contract as ``_is_no_such_container_error``: case-insensitive
    scaffolding, byte-exact network name, full-message match. Docker CLI v29
    may append exactly one ``exit status 1`` line; other diagnostics still fail.
    """
    message = (stderr or "").strip()
    match = _DOCKER_NO_SUCH_NETWORK_RE.fullmatch(message)
    if match is None:
        return False
    return (match["named"] or match["embedded"]) == network_name


class LocalContainerBackend(SandboxBackend):
    """Backend that manages sandbox containers locally using Docker or Apple Container.

    On macOS, automatically prefers Apple Container if available, otherwise falls back to Docker.
    On other platforms, uses Docker.

    Features:
    - Deterministic container naming for cross-process discovery
    - Port allocation with thread-safe utilities
    - Container lifecycle management (start/stop with --rm)
    - Support for volume mounts and environment variables
    """

    # Wall clock for a single `stop`. Comfortably above the runtime's own default
    # SIGKILL escalation (10s for docker/podman), so this only fires when the
    # daemon itself is wedged rather than truncating a slow-but-progressing stop.
    _STOP_TIMEOUT_SECONDS = 120.0
    _REMOVAL_CONFIRM_TIMEOUT = 2.0

    # Wall clock for a single `start`. `docker run -d` / `container run -d`
    # returns once the container has started, but it also performs the first
    # image pull. The sandbox image is larger than the proxy sidecar image, so
    # this budget is deliberately above the proxy pull timeout. The bound only
    # stops a wedged CLI from blocking sandbox creation forever; the port stays
    # reserved because the outcome is unknown, per the module's port rule.
    _START_TIMEOUT_SECONDS = 600.0

    def __init__(
        self,
        *,
        image: str,
        base_port: int,
        container_prefix: str,
        config_mounts: list,
        environment: dict[str, str],
        network_config: dict[str, object] | None = None,
        required_shell_sessions: int = 0,
    ):
        """Initialize the local container backend.

        Args:
            image: Container image to use.
            base_port: Base port number to start searching for free ports.
            container_prefix: Prefix for container names (e.g., "deer-flow-sandbox").
            config_mounts: Volume mount configurations from config (list of VolumeMountConfig).
            environment: Environment variables to inject into containers.
            required_shell_sessions: Minimum usable capacity, independent of image environment overrides.
        """
        self._image = image
        self._base_port = base_port
        self._container_prefix = container_prefix
        self._config_mounts = config_mounts
        self._environment = environment
        self._required_shell_sessions = required_shell_sessions
        self._network_config = network_config or {"mode": "open"}
        self._network_mode = str(self._network_config.get("mode", "open"))
        self._allow_synthetic_dns = False
        # Teardown reservations serialize each generation. Different sandbox
        # generations have independent entries; process restart also resets
        # the process-local PortAllocator, so these need no durable storage.
        self._pending_cleanup_ports: dict[str, tuple[str, int]] = {}
        # Native Apple / legacy metadata and incomplete startup may lack a
        # runtime generation. Tokens distinguish ownership of local reservations,
        # never container identity;
        # present-resource inspection must not inherit it. Name vacancy under
        # the provider's teardown fences is its sole fallback release proof.
        self._unknown_cleanup_ports: dict[str, dict[int, object]] = {}
        self._pending_cleanup_ports_lock = threading.Lock()
        self._runtime = self._detect_runtime()

        if self._network_mode != "open":
            if self._runtime != "docker":
                raise RuntimeError("sandbox.network restricted modes require Docker; Apple Container is not supported")
            self._require_restricted_network_support()
            self._allow_synthetic_dns = self._docker_server_is_desktop()

    @property
    def runtime(self) -> str:
        """The detected container runtime ("docker" or "container")."""
        return self._runtime

    @property
    def network_mode(self) -> str:
        return self._network_mode

    def _resource_names(self, sandbox_id: str) -> tuple[str, str]:
        digest = hashlib.sha256(f"{self._container_prefix}:{sandbox_id}".encode()).hexdigest()[:16]
        return f"deer-flow-netproxy-{digest}", f"deer-flow-sandbox-net-{digest}"

    def _egress_network_name(self, sandbox_id: str) -> str:
        digest = hashlib.sha256(f"{self._container_prefix}:{sandbox_id}".encode()).hexdigest()[:16]
        return f"deer-flow-sandbox-egress-{digest}"

    def _proxy_image(self) -> str:
        return str(
            self._network_config.get(
                "proxy_image",
                "ghcr.io/bytedance/deer-flow-sandbox-network-proxy:latest",
            )
        )

    def _sandbox_labels(self, sandbox_id: str) -> dict[str, str]:
        """Return the stable identity shared by every Docker sandbox mode."""
        return {
            "deerflow.sandbox_id": sandbox_id,
            "deerflow.role": "sandbox",
            "deerflow.network_mode": self._network_mode,
        }

    def _has_compatible_shell_capacity(self, inspection: _ContainerInspection) -> bool:
        """Check both the runtime minimum and any explicit environment override."""
        configured = self._environment.get("MAX_SHELL_SESSIONS")
        required = self._required_shell_sessions
        try:
            if configured is not None:
                required = max(required, int(configured))
        except (TypeError, ValueError):
            return False
        actual = inspection.max_shell_sessions if inspection.max_shell_sessions is not None else _AIO_DEFAULT_MAX_SHELL_SESSIONS
        if actual < required:
            return False
        # A reused container may predate the current Bash environment override.
        # Never admit it using the new client's larger semaphore budget.
        required_bash = int(self._environment.get("AIO_BASH_MAX_SESSIONS", "50"))
        actual_bash = inspection.max_bash_sessions if inspection.max_bash_sessions is not None else 50
        return actual_bash >= required_bash

    def _network_policy_digest(self) -> str:
        allow_domains = self._network_config.get("allow_domains", [])
        canonical_domains = sorted({value for value in allow_domains if isinstance(value, str)}) if isinstance(allow_domains, list) else []
        proxy_source = Path(__file__).with_name("network_proxy.py").read_bytes()
        material = {
            "schema": 1,
            "mode": self._network_mode,
            "allow_domains": canonical_domains,
            "approval": self._network_config.get("approval", "prompt"),
            "temporary_grant_ttl": self._network_config.get("temporary_grant_ttl", 300),
            "proxy_image": self._proxy_image(),
            "proxy_source_sha256": hashlib.sha256(proxy_source).hexdigest(),
            "allow_synthetic_dns": self._allow_synthetic_dns,
            "network": {
                "driver": "bridge",
                "internal": True,
                "gateway_mode_ipv4": "isolated",
                "gateway_mode_ipv6": "isolated",
            },
            "egress_network": {
                "driver": "bridge",
                "internal": False,
                "enable_icc": False,
            },
        }
        encoded = json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    def _restricted_labels(self, sandbox_id: str, role: str) -> dict[str, str]:
        return {
            "deerflow.sandbox_id": sandbox_id,
            "deerflow.role": role,
            "deerflow.network_mode": self._network_mode,
            _NETWORK_POLICY_DIGEST_LABEL: self._network_policy_digest(),
        }

    def _persisted_sandbox_mode(self, sandbox: _ContainerInspection, sandbox_id: str) -> str | None:
        """Classify an inspected container without claiming or mutating it.

        Matching DeerFlow identity labels are authoritative. Unlabelled
        containers can only be legacy ``open`` sandboxes: open mode preserves
        the historical name-based discovery contract, while a restricted
        process accepts the narrower legacy shape of the configured image with
        a published API port. Any partial/mismatched DeerFlow identity is left
        unmanaged so a configurable prefix cannot turn a sidecar or unrelated
        labelled container into a sandbox.
        """
        labels = sandbox.labels
        role = labels.get("deerflow.role")
        labelled_id = labels.get("deerflow.sandbox_id")
        labelled_mode = labels.get("deerflow.network_mode")
        identity_keys_present = any(key in labels for key in ("deerflow.role", "deerflow.sandbox_id", "deerflow.network_mode"))

        if role == "sandbox" and labelled_id == sandbox_id:
            # A missing/unknown value still proves DeerFlow ownership, but it
            # cannot be adopted under any current policy. Returning a sentinel
            # routes it through the fenced replacement path.
            return labelled_mode or "unknown"
        if identity_keys_present:
            return None

        if self._network_mode == "open":
            return "open"
        if sandbox.host_port is not None and sandbox.image == self._image:
            return "open"
        return None

    @staticmethod
    def _labels_match(actual: dict[str, str], expected: dict[str, str]) -> bool:
        return all(actual.get(key) == value for key, value in expected.items())

    def _inspect_network(self, network_name: str) -> _NetworkInspection | None:
        try:
            result = subprocess.run(
                ["docker", "network", "inspect", network_name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            raise RuntimeError(f"Failed to inspect restricted sandbox network {network_name}") from exc
        if result.returncode != 0:
            if _is_no_such_network_error(result.stderr or "", network_name):
                return None
            raise RuntimeError(f"Failed to inspect restricted sandbox network {network_name}: {(result.stderr or '').strip()}")
        try:
            payload = json.loads(result.stdout or "[]")
            entry = payload[0]
            return _NetworkInspection(
                driver=str(entry.get("Driver") or ""),
                internal=entry.get("Internal") is True,
                labels={str(key): str(value) for key, value in (entry.get("Labels") or {}).items()},
                options={str(key): str(value) for key, value in (entry.get("Options") or {}).items()},
                network_id=entry.get("Id"),
            )
        except (IndexError, TypeError, AttributeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Docker returned invalid inspection data for restricted sandbox network {network_name}") from exc

    def _network_matches_policy(self, network: _NetworkInspection, sandbox_id: str) -> bool:
        return (
            network.driver == "bridge"
            and network.internal
            and network.options.get(_NETWORK_GATEWAY_MODE_IPV4) == "isolated"
            and network.options.get(_NETWORK_GATEWAY_MODE_IPV6) == "isolated"
            and self._labels_match(network.labels, self._restricted_labels(sandbox_id, "network"))
        )

    def _egress_network_matches_policy(self, network: _NetworkInspection, sandbox_id: str) -> bool:
        return network.driver == "bridge" and not network.internal and network.options.get(_NETWORK_ENABLE_ICC) == "false" and self._labels_match(network.labels, self._restricted_labels(sandbox_id, "egress-network"))

    def _restricted_resources_status(
        self,
        sandbox_id: str,
        *,
        inspections: dict[str, _ContainerInspection] | None = None,
    ) -> str:
        """Return missing, compatible, or mismatch for one restricted sandbox set."""
        container_name = f"{self._container_prefix}-{sandbox_id}"
        proxy_name, network_name = self._resource_names(sandbox_id)
        egress_network_name = self._egress_network_name(sandbox_id)
        if inspections is None:
            inspections = self._batch_inspect([container_name, proxy_name], strict=True)
        sandbox = inspections.get(container_name)
        proxy = inspections.get(proxy_name)
        network = self._inspect_network(network_name)
        egress_network = self._inspect_network(egress_network_name)
        if sandbox is None and proxy is None and network is None and egress_network is None:
            return "missing"
        if sandbox is None or proxy is None or network is None or egress_network is None:
            return "mismatch"
        sandbox_matches = sandbox.host_port is None and sandbox.networks == frozenset({network_name}) and self._labels_match(sandbox.labels, self._restricted_labels(sandbox_id, "sandbox"))
        proxy_matches = (
            proxy.host_port is not None
            and proxy.image == self._proxy_image()
            and proxy.networks == frozenset({egress_network_name, network_name})
            and isinstance(proxy.relay_token, str)
            and len(proxy.relay_token) >= 32
            and self._labels_match(proxy.labels, self._restricted_labels(sandbox_id, "network-proxy"))
        )
        return "compatible" if sandbox_matches and proxy_matches and self._network_matches_policy(network, sandbox_id) and self._egress_network_matches_policy(egress_network, sandbox_id) else "mismatch"

    def _require_restricted_network_support(self) -> None:
        try:
            result = subprocess.run(
                ["docker", "version", "--format", "{{.Server.Version}}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                timeout=10,
            )
            major = int(result.stdout.strip().split(".", 1)[0])
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as exc:
            raise RuntimeError("sandbox.network restricted modes require a reachable Docker Engine 28 or newer") from exc
        if major < 28:
            raise RuntimeError("sandbox.network restricted modes require Docker Engine 28 or newer so both internal bridge gateway families can use isolated mode")

    def _docker_server_is_desktop(self) -> bool:
        """Detect Desktop from the daemon, including a Linux DooD Gateway."""
        return _docker_server_is_desktop()

    def _docker_has_managed_sandboxes(self) -> bool:
        """Keep using Docker while this prefix still has managed sandboxes.

        Restricted networking is Docker-only. On macOS, switching its config
        back to ``open`` must not make Apple Container hide the Docker
        resources that startup reconciliation needs to replace. The role
        label excludes fixed-name proxy sidecars even when a custom sandbox
        prefix overlaps their names.
        """
        try:
            result = subprocess.run(
                [
                    "docker",
                    "ps",
                    "--filter",
                    f"name={self._container_prefix}-",
                    "--filter",
                    "label=deerflow.role=sandbox",
                    "--format",
                    "{{.Names}}",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return False
        if result.returncode != 0:
            return False
        prefix = self._container_prefix + "-"
        return any(name.strip().startswith(prefix) for name in result.stdout.splitlines())

    def _detect_runtime(self) -> str:
        """Detect which container runtime to use.

        On macOS, prefer Apple Container if available, otherwise fall back to Docker.
        On other platforms, use Docker.

        Returns:
            "container" for Apple Container, "docker" for Docker.
        """
        if platform.system() == "Darwin" and self._network_mode == "open":
            try:
                result = subprocess.run(
                    ["container", "--version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=True,
                    timeout=5,
                )
                logger.info(f"Detected Apple Container: {result.stdout.strip()}")
                if self._docker_has_managed_sandboxes():
                    logger.info("Keeping Docker runtime so managed sandboxes remain visible to startup reconciliation")
                    return "docker"
                return "container"
            except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                logger.info("Apple Container not available, falling back to Docker")

        if platform.system() == "Darwin" and self._network_mode != "open":
            logger.info("sandbox.network mode %s requires Docker; skipping Apple Container detection", self._network_mode)

        return "docker"

    # ── SandboxBackend interface ──────────────────────────────────────────

    def create(
        self,
        thread_id: str | None,
        sandbox_id: str,
        extra_mounts: list[tuple[str, str, bool]] | None = None,
        *,
        config_mount_exclusion_root: str | None = None,
        user_id: str | None = None,
        provision_lark_cli_runtime: bool = False,
        provision_lark_cli_broker: bool = False,
    ) -> SandboxInfo:
        """Start a new container and return its connection info.

        Args:
            thread_id: Thread ID for which the sandbox is being created. Useful for backends that want to organize sandboxes by thread.
            sandbox_id: Deterministic sandbox identifier (used in container name).
            extra_mounts: Additional volume mounts as (host_path, container_path, read_only) tuples.
            config_mount_exclusion_root: Exclude config-level mounts at or
                below this container path. Policy-scoped skill projections use
                this to prevent a nested operator mount from overlaying an
                excluded skill back into the restricted view.
            user_id: User bucket already reflected in extra_mounts. Accepted for
                interface compatibility with remote backends.
            provision_lark_cli_runtime: Ignored — the local backend provisions the
                lark-cli runtime via the Gateway-download bind mount in extra_mounts.
            provision_lark_cli_broker: Ignored — the local backend has no sandbox
                boundary to protect, so it keeps the credential-mount overlay.

        Returns:
            SandboxInfo with container details.

        Raises:
            RuntimeError: If the container fails to start.
            subprocess.TimeoutExpired: If the runtime CLI does not return within
                the start timeout. In open mode the port stays reserved and is
                recorded for reconciliation, because the container may have
                been created; restricted modes roll back through the sidecar
                cleanup instead.
        """
        del user_id, provision_lark_cli_runtime, provision_lark_cli_broker
        container_name = f"{self._container_prefix}-{sandbox_id}"

        if self._network_mode == "open":
            self._reconcile_uncertain_open_start(sandbox_id)

        # Retry loop: if Docker rejects the port (e.g. a stale container still
        # holds the binding after a process restart), skip that port and try the
        # next one.  The socket-bind check in get_free_port mirrors Docker's
        # 0.0.0.0 bind, but Docker's port-release can be slightly asynchronous,
        # so a reactive fallback here ensures we always make progress.
        _next_start = self._base_port
        container_id: str | None = None
        apple_generation: str | None = None
        relay_token: str | None = None
        port: int = 0
        for _attempt in range(10):
            port = get_free_port(start_port=_next_start)
            proxy_state = _RestrictedProxyState() if self._network_mode != "open" else None
            # The open-mode token marks a start whose outcome is unknown, so the
            # next request can reconcile a leftover Created container before
            # retrying; the restricted token records proxy removal evidence.
            uncertain_start = None if proxy_state is not None else _UncertainStart()
            token = proxy_state if proxy_state is not None else uncertain_start
            # Register before the runtime can expose this attempt to teardown.
            with self._pending_cleanup_ports_lock:
                self._unknown_cleanup_ports.setdefault(sandbox_id, {})[port] = token
            try:
                if self._network_mode == "open":
                    if self._runtime == "container":
                        apple_generation = secrets.token_hex(16)
                        labels = {_APPLE_GENERATION_LABEL: apple_generation}
                    else:
                        # Record which start created this container, so a later
                        # attempt can tell this generation from a newer one.
                        labels = {**self._sandbox_labels(sandbox_id), _START_TOKEN_LABEL: uncertain_start.start_token}
                    container_id = self._start_container(
                        container_name,
                        port,
                        extra_mounts,
                        config_mount_exclusion_root=config_mount_exclusion_root,
                        labels=labels,
                        on_spawn_failure=partial(self._release_startup_port, sandbox_id, port, token),
                    )
                else:
                    relay_token = secrets.token_urlsafe(32)
                    container_id = self._start_restricted_sandbox(
                        sandbox_id,
                        container_name,
                        port,
                        extra_mounts,
                        config_mount_exclusion_root=config_mount_exclusion_root,
                        relay_token=relay_token,
                        proxy_state=proxy_state,
                    )
                generation = apple_generation or container_id
                if generation:
                    with self._pending_cleanup_ports_lock:
                        if self._unknown_cleanup_ports.get(sandbox_id, {}).get(port) is token:
                            self._forget_unknown_cleanup_port(sandbox_id, port)
                            self._pending_cleanup_ports[generation] = (sandbox_id, port)
                break
            except _ExistingRestrictedSandbox as exc:
                if proxy_state is not None:
                    self._release_failed_restricted_port(sandbox_id, port, proxy_state)
                else:
                    self._release_startup_port(sandbox_id, port, token)
                return exc.info
            except BaseException as exc:
                if proxy_state is not None:
                    released = self._release_failed_restricted_port(sandbox_id, port, proxy_state)
                    if not released:
                        raise
                elif isinstance(exc, RuntimeError):
                    # A non-zero runtime exit can happen after the container was
                    # created (for example a failed host-port bind), so release
                    # the reservation only with the same evidence the timeout
                    # path uses: a vacant name, or the removal of this start's
                    # own leftover.
                    self._reconcile_uncertain_open_start(sandbox_id)
                if not isinstance(exc, RuntimeError):
                    raise
                err = str(exc)
                err_lower = err.lower()
                # Port already bound: skip this port and retry with the next one.
                if "port is already allocated" in err or "address already in use" in err_lower:
                    logger.warning(f"Port {port} rejected by Docker (already allocated), retrying with next port")
                    _next_start = port + 1
                    continue
                # Container-name conflict: another process may have already started
                # the deterministic sandbox container for this sandbox_id. Try to
                # discover and adopt the existing container instead of failing.
                if "is already in use by container" in err_lower or "conflict. the container name" in err_lower:
                    if proxy_state is None:
                        # Docker refused at create time, so this attempt created
                        # no container and its reservation holds nothing; keep
                        # only the reservations a prior uncertain start owns.
                        self._release_startup_port(sandbox_id, port, token)
                    logger.warning(f"Container name {container_name} already in use, attempting to discover existing sandbox instance")
                    try:
                        existing = self.discover(sandbox_id)
                    except Exception:
                        logger.warning("Could not probe conflicting sandbox %s", sandbox_id, exc_info=True)
                        if proxy_state is None:
                            raise
                        raise exc
                    if existing is not None and not existing.requires_replacement:
                        return existing
                raise
        else:
            raise RuntimeError("Could not start sandbox container: all candidate ports are already allocated by Docker")

        # When running inside Docker (DooD), sandbox containers are reachable via
        # host.docker.internal rather than localhost (they run on the host daemon).
        sandbox_host = _normalize_sandbox_host_for_url(os.environ.get("DEER_FLOW_SANDBOX_HOST", "localhost"))
        return SandboxInfo(
            sandbox_id=sandbox_id,
            sandbox_url=f"http://{sandbox_host}:{port}",
            container_name=container_name,
            container_id=container_id,
            apple_generation=apple_generation,
            request_headers={RELAY_AUTH_HEADER: relay_token} if relay_token is not None else {},
        )

    def _release_failed_restricted_port(self, sandbox_id: str, port: int, proxy_state: _RestrictedProxyState) -> bool:
        """Return this reservation only with absence evidence and release ownership.

        Uncertain ports stay in the existing cleanup ledger until fenced absent
        teardown. Ordinary create calls do not reconcile earlier failures.
        """
        if proxy_state.proxy_may_exist:
            proxy_name, _ = self._resource_names(sandbox_id)
            try:
                if proxy_name in self._inspect_container_entries([proxy_name], timeout=5):
                    return False
            except Exception:
                logger.warning("Could not confirm proxy absence for sandbox %s; retaining its port", sandbox_id, exc_info=True)
                return False
        return self._release_startup_port(sandbox_id, port, proxy_state)

    def _release_startup_port(self, sandbox_id: str, port: int, token: object) -> bool:
        with self._pending_cleanup_ports_lock:
            if self._unknown_cleanup_ports.get(sandbox_id, {}).get(port) is not token:
                return False
            self._forget_unknown_cleanup_port(sandbox_id, port)
        release_port(port)
        return True

    def _reconcile_uncertain_open_start(self, sandbox_id: str) -> None:
        """Resolve this process's prior open-mode start before retrying it.

        ``docker run --rm`` can time out, or exit non-zero after the daemon
        already created the container, and that container then stays in
        ``Created`` state: ``--rm`` only removes a container that ran, and
        ``discover`` only sees running containers, so both the name and the
        reserved port would otherwise be stranded. Reconcile only entries
        this process recorded as uncertain. Release their ports once the
        runtime proves the name vacant, or after removing the inspected
        generation by its immutable ID without force: a container that starts
        between inspection and removal refuses the removal, and a name reused by
        a newer generation keeps both. Removal also requires the container's
        recorded start label, so a generation this process did not start stays.
        A name provably held by another generation releases the reservations
        instead, because every attempt shares this one name and none of them
        can own a container while another generation holds it. Any other
        uncertainty retains both.
        """
        with self._pending_cleanup_ports_lock:
            uncertain = {port: token for port, token in self._unknown_cleanup_ports.get(sandbox_id, {}).items() if isinstance(token, _UncertainStart)}
        if not uncertain:
            return

        container_name = f"{self._container_prefix}-{sandbox_id}"
        try:
            entry = self._inspect_container_entries([container_name], timeout=5).get(container_name)
        except RuntimeError:
            logger.warning(
                "Could not inspect the container from an uncertain start for sandbox %s; retaining its reservations",
                sandbox_id,
                exc_info=True,
            )
            return

        if entry is not None:
            if self._runtime != "docker" or (entry.get("State") or {}).get("Running") is not False:
                # Apple Container exposes no Docker creation state, and a
                # running or unrecognized container may be adoptable; neither
                # authorizes removing the container or releasing its port.
                # This is also the one outcome that never self-heals, so name
                # the retained reservations and the manual cleanup step.
                logger.warning(
                    "Container %s for sandbox %s cannot be proven to be a non-running leftover; retaining ports %s. Inspect it and remove it with `%s rm` if the sandbox stays unavailable",
                    container_name,
                    sandbox_id,
                    sorted(uncertain),
                    self._runtime,
                )
                return
            labels = (entry.get("Config") or {}).get("Labels") or {}
            if labels.get("deerflow.role") != "sandbox" or labels.get("deerflow.sandbox_id") != sandbox_id:
                logger.warning(
                    "Container %s from an uncertain start is not owned by sandbox %s; not removing it and releasing ports %s",
                    container_name,
                    sandbox_id,
                    sorted(uncertain),
                )
                # Every attempt uses this deterministic name, so a holder that
                # is provably not ours means none of our uncertain attempts
                # created a container; their reservations hold nothing.
                self._release_uncertain_ports(sandbox_id, uncertain)
                return
            if labels.get(_START_TOKEN_LABEL) not in {token.start_token for token in uncertain.values()}:
                # The name holds a generation this process did not record as
                # an uncertain start; it belongs to another attempt or an
                # older process, and removing it could delete live work.
                logger.warning(
                    "Container %s from an uncertain start was not created by a recorded start; not removing it and releasing ports %s",
                    container_name,
                    sorted(uncertain),
                )
                self._release_uncertain_ports(sandbox_id, uncertain)
                return
            container_id = entry.get("Id")
            if not isinstance(container_id, str) or not container_id:
                logger.warning(
                    "Container %s from an uncertain start has no runtime generation; retaining its reservations",
                    container_name,
                )
                return
            try:
                # Remove the inspected generation, not the reusable name, and
                # without force: a container that started after the inspection
                # refuses removal, and a newer generation under the same name is
                # left untouched.
                removed = subprocess.run(
                    [self._runtime, "rm", container_id],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                )
            except (OSError, subprocess.SubprocessError):
                # An unconfirmed removal must retain the container and its
                # reservations; the next attempt reconciles again.
                logger.warning(
                    "Could not remove leftover container %s from an uncertain start; retaining its reservations",
                    container_name,
                    exc_info=True,
                )
                return
            if removed.returncode != 0:
                if not _is_no_such_container_error(removed.stderr or "", container_id):
                    logger.warning(
                        "Could not remove leftover container %s (%s) from an uncertain start; retaining its reservations: %s",
                        container_name,
                        container_id,
                        (removed.stderr or "").strip(),
                    )
                    return
                # The inspected generation is already gone, but the
                # deterministic name can have been reused since. Release only
                # after a fresh inspection proves the name vacant.
                try:
                    reused = self._inspect_container_entries([container_name], timeout=5).get(container_name)
                except RuntimeError:
                    logger.warning(
                        "Could not confirm the name %s is vacant after an uncertain start; retaining its reservations",
                        container_name,
                        exc_info=True,
                    )
                    return
                if reused is not None:
                    logger.info(
                        "Container name %s is held by a newer generation after an uncertain start; retaining its reservations",
                        container_name,
                    )
                    return
                logger.info("Leftover container %s from an uncertain start was already gone", container_name)
            else:
                logger.info("Removed leftover container %s from an uncertain start", container_name)

        self._release_uncertain_ports(sandbox_id, uncertain)

    def _release_uncertain_ports(self, sandbox_id: str, uncertain: dict[int, _UncertainStart]) -> None:
        """Release the given uncertain reservations that this process still owns."""
        with self._pending_cleanup_ports_lock:
            current = self._unknown_cleanup_ports.get(sandbox_id)
            for port, token in uncertain.items():
                if current is not None and current.get(port) is token:
                    self._forget_unknown_cleanup_port(sandbox_id, port)
                    release_port(port)

    def _start_restricted_sandbox(
        self,
        sandbox_id: str,
        container_name: str,
        port: int,
        extra_mounts: list[tuple[str, str, bool]] | None,
        *,
        config_mount_exclusion_root: str | None,
        relay_token: str,
        proxy_state: _RestrictedProxyState | None = None,
    ) -> str:
        proxy_name, network_name = self._resource_names(sandbox_id)
        egress_network_name = self._egress_network_name(sandbox_id)
        # Record which start created the main container. The shared restricted
        # labels are identical for every launch of this sandbox under one
        # policy, so only a per-start label lets the rollback prove a leftover
        # came from this attempt before removing it.
        start_token = secrets.token_hex(16)
        resource_status = self._restricted_resources_status(sandbox_id)
        if resource_status == "mismatch":
            # Enumeration/provisioning is deliberately non-destructive. A
            # mismatched set can still belong to a live Gateway from an older
            # rolling-deployment revision, so only the provider may replace it
            # after acquiring both teardown fences.
            raise RuntimeError(f"Restricted sandbox {sandbox_id} requires ownership-fenced replacement")
        if resource_status == "compatible":
            existing = self.discover(sandbox_id)
            if existing is not None and not existing.requires_replacement:
                raise _ExistingRestrictedSandbox(existing)
            raise RuntimeError(f"Restricted sandbox {sandbox_id} already exists but is not ready for adoption")

        try:
            self._create_internal_network(network_name, sandbox_id)
            self._create_egress_network(egress_network_name, sandbox_id)
            self._start_network_proxy(proxy_name, network_name, egress_network_name, container_name, port, sandbox_id, relay_token, proxy_state)
            proxy_url = f"http://{proxy_name}:3128"
            return self._start_container(
                container_name,
                port,
                extra_mounts,
                config_mount_exclusion_root=config_mount_exclusion_root,
                network_override=network_name,
                publish_port=False,
                extra_environment={
                    "HTTP_PROXY": proxy_url,
                    "HTTPS_PROXY": proxy_url,
                    "ALL_PROXY": proxy_url,
                    "http_proxy": proxy_url,
                    "https_proxy": proxy_url,
                    "all_proxy": proxy_url,
                    "NO_PROXY": "localhost,127.0.0.1,::1",
                    "no_proxy": "localhost,127.0.0.1,::1",
                    # The upstream AIO image uses these to configure Chromium;
                    # Chromium does not consistently consume shell proxy vars.
                    "PROXY_SERVER": f"{proxy_name}:3128",
                    "PROXY_EXCLUDE": "localhost,127.0.0.1,::1",
                },
                labels={**self._restricted_labels(sandbox_id, "sandbox"), _START_TOKEN_LABEL: start_token},
            )
        except BaseException as exc:
            message = str(exc).lower()
            if "is already in use by container" in message or "conflict. the container name" in message:
                try:
                    existing = self.discover(sandbox_id)
                    resource_status = "compatible" if existing is not None and not existing.requires_replacement else self._restricted_resources_status(sandbox_id)
                except Exception:
                    # An unavailable peer probe cannot authorize rollback or
                    # replace the error that caused creation to fail.
                    logger.warning("Could not probe conflicting sandbox %s", sandbox_id, exc_info=True)
                    raise exc
                if existing is not None and not existing.requires_replacement:
                    raise _ExistingRestrictedSandbox(existing) from exc
                # A peer may still be provisioning the deterministic resource
                # set. Never roll it back just because its readiness check has
                # not completed yet.
                if resource_status != "missing":
                    raise
            try:
                self._cleanup_restricted_resources(sandbox_id, proxy_state=proxy_state, start_token=start_token)
            except Exception:
                logger.warning("Restricted sandbox rollback failed for %s", sandbox_id, exc_info=True)
            raise

    def _create_internal_network(self, network_name: str, sandbox_id: str) -> None:
        existing = self._inspect_network(network_name)
        if existing is not None:
            if self._network_matches_policy(existing, sandbox_id):
                return
            raise RuntimeError(f"Restricted sandbox network {network_name} exists with incompatible policy or isolation settings")
        labels = self._restricted_labels(sandbox_id, "network")
        result = subprocess.run(
            [
                "docker",
                "network",
                "create",
                "--driver",
                "bridge",
                "--internal",
                "--opt",
                f"{_NETWORK_GATEWAY_MODE_IPV4}=isolated",
                "--opt",
                f"{_NETWORK_GATEWAY_MODE_IPV6}=isolated",
                *(item for key, value in labels.items() for item in ("--label", f"{key}={value}")),
                network_name,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Failed to create restricted sandbox network: {result.stderr.strip()}")

    def _create_egress_network(self, network_name: str, sandbox_id: str) -> None:
        existing = self._inspect_network(network_name)
        if existing is not None:
            if self._egress_network_matches_policy(existing, sandbox_id):
                return
            raise RuntimeError(f"Restricted sandbox egress network {network_name} exists with incompatible policy or isolation settings")
        labels = self._restricted_labels(sandbox_id, "egress-network")
        result = subprocess.run(
            [
                "docker",
                "network",
                "create",
                "--driver",
                "bridge",
                "--opt",
                f"{_NETWORK_ENABLE_ICC}=false",
                *(item for key, value in labels.items() for item in ("--label", f"{key}={value}")),
                network_name,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Failed to create restricted sandbox egress network: {result.stderr.strip()}")

    def _start_network_proxy(
        self,
        proxy_name: str,
        network_name: str,
        egress_network_name: str,
        container_name: str,
        port: int,
        sandbox_id: str,
        relay_token: str,
        proxy_state: _RestrictedProxyState | None = None,
    ) -> None:
        allow_domains = self._network_config.get("allow_domains", [])
        proxy_image = self._proxy_image()
        labels = self._restricted_labels(sandbox_id, "network-proxy")
        port_mapping = f"{_resolve_docker_bind_host()}:{port}:8080"
        cmd = [
            "docker",
            "create",
            "--rm",
            "--cap-drop=ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "256m",
            "--cpus",
            "1",
            "--pids-limit",
            "128",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=16m",
            "--user",
            "65532:65532",
            "-p",
            port_mapping,
            "--network",
            egress_network_name,
            "--name",
            proxy_name,
            *(item for key, value in labels.items() for item in ("--label", f"{key}={value}")),
            "-e",
            f"DEERFLOW_NETWORK_MODE={self._network_mode}",
            "-e",
            f"DEERFLOW_ALLOW_DOMAINS_JSON={json.dumps(allow_domains, separators=(',', ':'))}",
            "-e",
            f"DEERFLOW_SANDBOX_TARGET={container_name}:8080",
            "-e",
            f"DEERFLOW_ALLOW_SYNTHETIC_DNS={'1' if self._allow_synthetic_dns else '0'}",
            "-e",
            f"DEERFLOW_RECORD_DENIALS={'1' if self._network_mode == 'allowlist' and self._network_config.get('approval', 'prompt') == 'prompt' else '0'}",
            "-e",
            f"{RELAY_TOKEN_ENV}={relay_token}",
            proxy_image,
            "sh",
            "-c",
            f"while [ ! -f {_NETWORK_PROXY_CONTAINER_SCRIPT} ]; do sleep 0.05; done; exec python {_NETWORK_PROXY_CONTAINER_SCRIPT} serve",
        ]
        # First use may pull the sidecar image. The proxy image is typically
        # smaller than the sandbox image, so this shorter budget is still
        # generous for its download and avoids killing Docker mid-pull.
        if proxy_state is not None:
            proxy_state.proxy_may_exist = True
        try:
            created = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
        except (FileNotFoundError, PermissionError):
            if proxy_state is not None:
                proxy_state.proxy_may_exist = False
            raise
        if created.returncode != 0:
            message = created.stderr.lower()
            if proxy_state is not None and ("is already in use by container" in message or "conflict. the container name" in message):
                proxy_state.proxy_may_exist = False
            raise RuntimeError(f"Failed to create sandbox network proxy: {created.stderr.strip()}")
        connected = subprocess.run(
            ["docker", "network", "connect", network_name, proxy_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if connected.returncode != 0:
            raise RuntimeError(f"Failed to connect sandbox network proxy: {connected.stderr.strip()}")
        started = subprocess.run(
            ["docker", "start", proxy_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if started.returncode != 0:
            raise RuntimeError(f"Failed to start sandbox network proxy: {started.stderr.strip()}")
        source = Path(__file__).with_name("network_proxy.py")
        copied = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                proxy_name,
                "python",
                "-c",
                (f"import pathlib,sys; p=pathlib.Path({_NETWORK_PROXY_CONTAINER_SCRIPT!r}); tmp=p.with_suffix('.tmp'); tmp.write_bytes(sys.stdin.buffer.read()); tmp.replace(p)"),
            ],
            input=source.read_bytes(),
            capture_output=True,
            timeout=15,
        )
        if copied.returncode != 0:
            raise RuntimeError(f"Failed to install sandbox network proxy: {(copied.stderr or b'').decode(errors='replace').strip()}")

    def _docker_generation_entry(self, target: DockerTeardownTarget) -> dict | None:
        """Inspect the originally acquired physical container, including after name reuse."""
        if self._runtime != "docker":
            raise RuntimeError("Physical container teardown requires Docker")
        entry = self._inspect_container_entries([target.container_id], timeout=5, by_id=True).get(target.container_id)
        if entry is not None and entry.get("Name") != f"/{self._container_prefix}-{target.sandbox_id}":
            raise RuntimeError("Docker teardown target no longer has its managed container name")
        return entry

    def generation_absent(self, target: DockerTeardownTarget) -> bool:
        return self._docker_generation_entry(target) is None

    def teardown_complete(self, target: DockerTeardownTarget) -> bool:
        """Read-only proof that the original container and its captured resources are gone."""
        if not self.generation_absent(target):
            return False
        if not target.resources_captured:
            self.capture_docker_resources(target)
        if target.proxy_id and self._inspect_container_entries([target.proxy_id], by_id=True):
            return False
        return all(self._inspect_network(network_id) is None for network_id in target.network_ids)

    def capture_docker_resources(self, target: DockerTeardownTarget) -> DockerTeardownTarget:
        """Bind restricted resources to the original container before any destructive I/O."""
        main = self._docker_generation_entry(target)
        if main is None:
            # Without the main container an auxiliary's logical name alone is
            # ambiguous. Any remaining resources must be proven to belong to B.
            proxy_name, network_name = self._resource_names(target.sandbox_id)
            main_name = f"{self._container_prefix}-{target.sandbox_id}"
            entries = self._inspect_container_entries([main_name, proxy_name], timeout=5)
            networks = [self._inspect_network(name) for name in (network_name, self._egress_network_name(target.sandbox_id))]
            proxy = entries.get(proxy_name)
            if proxy is not None or any(networks):
                successor = entries.get(main_name)
                if successor is None or successor.get("Id") == target.container_id:
                    raise RuntimeError("Cannot attribute remaining Docker network resources to the absent container")
                # This is read-only. Never add the successor's IDs to A's journal.
                successor_target = replace(target, container_id=successor.get("Id"))
                owned = self._capture_present_resources(successor_target, successor)
                if (proxy is not None and owned.proxy_id != proxy.get("Id")) or {net.network_id for net in networks if net} != set(owned.network_ids):
                    raise RuntimeError("Cannot attribute remaining Docker network resources to the replacement")
            return replace(target, resources_captured=True)
        return self._capture_present_resources(target, main)

    def _capture_present_resources(self, target: DockerTeardownTarget, main: dict) -> DockerTeardownTarget:
        labels = main["Config"]["Labels"] or {}
        if labels.keys() & {"deerflow.role", "deerflow.sandbox_id", "deerflow.network_mode"}:
            if labels.get("deerflow.sandbox_id") != target.sandbox_id or labels.get("deerflow.role") != "sandbox":
                raise RuntimeError("Cannot verify the managed Docker sandbox identity")
            mode = labels.get("deerflow.network_mode")
        else:
            mode = "open"  # Older open sandboxes have no DeerFlow labels.
        if mode == "open":
            return replace(target, resources_captured=True)
        if mode not in {"allowlist", "isolated"}:
            raise RuntimeError("Cannot verify the Docker sandbox network mode")

        proxy_name, network_name = self._resource_names(target.sandbox_id)
        egress_name = self._egress_network_name(target.sandbox_id)
        proxy = self._inspect_container_entries([proxy_name], timeout=5).get(proxy_name)
        internal_id = self._attached_network_id(main, network_name)
        network_ids = [internal_id]
        proxy_id = None
        if proxy is None:
            if self._inspect_network(egress_name) is not None:
                raise RuntimeError("Cannot attribute an egress network without its attached Docker proxy")
        else:
            proxy_labels = proxy["Config"]["Labels"] or {}
            if proxy_labels.get("deerflow.sandbox_id") != target.sandbox_id or proxy_labels.get("deerflow.role") != "network-proxy" or self._attached_network_id(proxy, network_name) != internal_id:
                raise RuntimeError("Cannot verify the Docker proxy belongs to the original sandbox network")
            proxy_id = proxy.get("Id")
            if not isinstance(proxy_id, str) or not re.fullmatch(r"[0-9a-f]{64}", proxy_id):
                raise RuntimeError("Docker did not attest the network proxy ID")
            network_ids.append(self._attached_network_id(proxy, egress_name))

        for network_id, role in zip(network_ids, ("network", "egress-network"), strict=False):
            network = self._inspect_network(network_id)
            if network is None or network.network_id != network_id or network.labels.get("deerflow.sandbox_id") != target.sandbox_id or network.labels.get("deerflow.role") != role:
                raise RuntimeError("Cannot verify ownership of the attached Docker network")
        if self.generation_absent(target):
            raise RuntimeError("Original Docker container disappeared while capturing network resources")
        return replace(target, proxy_id=proxy_id, network_ids=tuple(network_ids), resources_captured=True)

    @staticmethod
    def _attached_network_id(entry: dict, name: str) -> str:
        attachment = (entry["NetworkSettings"]["Networks"] or {}).get(name) or {}
        network_id = attachment.get("NetworkID")
        if not isinstance(network_id, str) or not re.fullmatch(r"[0-9a-f]{64}", network_id):
            raise RuntimeError(f"Docker did not attest the attached network ID for {name}")
        return network_id

    def destroy_generation(self, target: DockerTeardownTarget) -> None:
        """Finish a captured Docker cleanup by immutable IDs under the provider's lease."""
        if not target.resources_captured:
            raise RuntimeError("Docker teardown resources must be captured before stopping the container")
        main = self._docker_generation_entry(target)
        port_holder = main
        proxy = None
        if target.proxy_id:
            proxy = self._inspect_container_entries([target.proxy_id], by_id=True).get(target.proxy_id)
            if proxy is not None:
                if main is None:
                    # A still-running replacement might share the original private
                    # network and proxy. Docker protects attached networks from rm,
                    # but stopping their proxy would cut off that replacement.
                    main_name = f"{self._container_prefix}-{target.sandbox_id}"
                    replacement = self._inspect_container_entries([main_name], timeout=5).get(main_name)
                    if replacement is not None:
                        networks = replacement["NetworkSettings"]["Networks"]
                        if not networks or any(self._attached_network_id(replacement, name) in target.network_ids for name in networks):
                            raise RuntimeError("Cannot verify that the replacement is independent of the captured Docker proxy")
                port_holder = proxy
        # Claim only a reservation this process made for the port Docker
        # actually bound to the original generation. Its startup receipt may
        # still be in flight. A late receipt must not release the port twice.
        if port_holder is not None:
            port = _extract_host_port(port_holder, 8080, include_stopped=True)
            with self._pending_cleanup_ports_lock:
                if port and port in self._unknown_cleanup_ports.get(target.sandbox_id, {}):
                    self._forget_unknown_cleanup_port(target.sandbox_id, port)
                    self._pending_cleanup_ports[target.container_id] = (target.sandbox_id, port)
        if target.proxy_id and proxy is not None:
            self._remove_proxy_container(target.proxy_id)
        if main is not None:
            self._stop_container(target.container_id)
            remaining = self._docker_generation_entry(target)
            if remaining is not None:
                # A Docker container that was never started is not auto-removed
                # on stop. A non-forced rm also tolerates older --rm settings.
                self._remove_docker_container(target.container_id)
        for network_id in target.network_ids:
            self._remove_network(network_id, strict=True)
        if not self.teardown_complete(target):
            raise RuntimeError("Docker has not confirmed removal of the original container and its network resources")
        self._release_generation_port(target.sandbox_id, target.container_id)

    def destroy(self, info: SandboxInfo) -> None:
        """Stop the container and release its port."""
        if self._runtime == "container" and info.apple_generation:
            name = f"{self._container_prefix}-{info.sandbox_id}"
            current = self._inspect_apple_container(name)
            if current is not None:
                identity = compare_generation(info, current.generation)
                if identity == "unknown":
                    raise RuntimeError(f"Could not verify the generation of Apple container {name}")
                if identity is None:
                    self._stop_container(name)
            self._release_generation_port(info.sandbox_id, info.apple_generation)
            return

        try:
            port = urlsplit(info.sandbox_url).port
        except (TypeError, ValueError):
            port = None
        generation = info.container_id if self._runtime == "docker" else None
        if generation:
            with self._pending_cleanup_ports_lock:
                pending = self._pending_cleanup_ports.get(generation)
                port = pending[1] if pending is not None else port
                if port:
                    pending = (info.sandbox_id, port)
                    self._pending_cleanup_ports[generation] = pending
                    # Teardown now owns the release. Retire the startup token
                    # before I/O so a late creation failure cannot release twice.
                    self._forget_unknown_cleanup_port(info.sandbox_id, port)
        elif port:
            with self._pending_cleanup_ports_lock:
                pending = None
                if (info.sandbox_id, port) not in self._pending_cleanup_ports.values():
                    pending = object()
                    self._unknown_cleanup_ports.setdefault(info.sandbox_id, {})[port] = pending
        restricted_cleanup = self._runtime == "docker" and (self._network_mode != "open" or info.requires_replacement)
        # Keep the main generation inspectable if proxy teardown fails. Once
        # its proxy is removed, a failed main stop retains the known reservation
        # above for a subsequent generation-fenced retry.
        if restricted_cleanup:
            self._remove_restricted_proxy(info.sandbox_id)
        # Prefer Docker's generation ID; names also support older metadata and
        # Apple Container's caller-selected identity.
        stop_target = info.container_id or info.container_name
        if stop_target:
            self._stop_container(stop_target)
        # The proxy has been removed and the main stop succeeded. Network
        # cleanup cannot retain this host port, and a timeout there must not
        # strand its reservation after the main generation disappears.
        if generation:
            with self._pending_cleanup_ports_lock:
                if pending is not None and self._pending_cleanup_ports.get(generation) is pending:
                    release_port(pending[1])
                    self._pending_cleanup_ports.pop(generation)
        elif port:
            with self._pending_cleanup_ports_lock:
                if pending is not None and self._unknown_cleanup_ports.get(info.sandbox_id, {}).get(port) is pending:
                    release_port(port)
                    self._forget_unknown_cleanup_port(info.sandbox_id, port)
        if restricted_cleanup:
            self._cleanup_restricted_resources(info.sandbox_id, stop_sandbox=False, remove_proxy=False)

    def _forget_unknown_cleanup_port(self, sandbox_id: str, port: int) -> None:
        """Remove a released reservation; caller holds the cleanup ledger lock."""
        pending = self._unknown_cleanup_ports.get(sandbox_id)
        if pending is not None:
            pending.pop(port, None)
            if not pending:
                self._unknown_cleanup_ports.pop(sandbox_id)

    def complete_absent_teardown(self, sandbox_id: str) -> None:
        """Release local reservations after fenced, authoritative name vacancy.

        A timed-out stop can still remove its container. The provider calls this
        only after confirming absence under both teardown fences, before it
        retires quarantine records. Metadata inspection stays read-only.
        """
        if self._runtime == "docker":
            # A timeout can remove the main container before its deterministic
            # sidecar/networks are cleaned. Retry even after a process restart,
            # where the local reservation ledger is empty. Unknown cleanup
            # failures must retain quarantine instead of stranding new creation
            # behind the existing-resource mismatch guard.
            self._cleanup_restricted_resources(sandbox_id, stop_sandbox=False, strict=True)
        with self._pending_cleanup_ports_lock:
            ports = {port for owner_id, port in self._pending_cleanup_ports.values() if owner_id == sandbox_id}
            ports.update(self._unknown_cleanup_ports.pop(sandbox_id, {}))
            # Drop every reservation owned by this logical ID from both ledgers
            # in one pass. The set union releases each port at most once even if
            # a reservation ever exists in both ledgers.
            retained = {generation: entry for generation, entry in self._pending_cleanup_ports.items() if entry[0] != sandbox_id}
            self._pending_cleanup_ports.clear()
            self._pending_cleanup_ports.update(retained)
            for port in ports:
                release_port(port)

    def retire_replaced_instance(self, info: SandboxInfo) -> None:
        # Names, sidecars and networks may now belong to the replacement.
        generation = info.generation
        if generation:
            self._release_generation_port(info.sandbox_id, generation)

    def _release_generation_port(self, sandbox_id: str, container_id: str) -> None:
        with self._pending_cleanup_ports_lock:
            entry = self._pending_cleanup_ports.get(container_id)
            if entry is not None and entry[0] == sandbox_id:
                self._pending_cleanup_ports.pop(container_id)
                release_port(entry[1])

    @property
    def restricted_network_enabled(self) -> bool:
        return self._network_mode != "open"

    def is_alive(self, info: SandboxInfo, *, check_liveness: bool = True) -> bool:
        """Check runtime liveness and validate the restricted network before reuse."""
        if check_liveness:
            if not info.container_name:
                return False
            if self._runtime == "container":
                return bool(info.apple_generation) and self._is_container_running(info.container_name, apple_generation=info.apple_generation)
            if not self._is_container_running(info.container_name):
                return False
            if self.restricted_network_enabled:
                proxy_name, _ = self._resource_names(info.sandbox_id)
                if not self._is_container_running(proxy_name):
                    return False
        return not self.restricted_network_enabled or self._restricted_resources_status(info.sandbox_id) == "compatible"

    def _verify_apple_endpoint_owner(self, name: str, info: SandboxInfo) -> InstanceProbe | None:
        current = self._inspect_apple_container(name)
        if current is None:
            return "gone"
        # Older metadata stored the CLI name in container_id; it cannot attest a launch.
        if info.apple_generation is None:
            return "unknown"
        identity = compare_generation(info, current.generation)
        if identity is not None:
            return identity
        # Apple stop addresses a reusable name. A stopped state cannot authorize recovery teardown.
        if current.state != "running" or current.host_port is None or current.host_port != urlsplit(info.sandbox_url).port:
            return "unknown"
        return None

    def probe_instance(self, info: SandboxInfo) -> InstanceProbe:
        name = f"{self._container_prefix}-{info.sandbox_id}"
        if self._runtime == "container":
            identity = self._verify_apple_endpoint_owner(name, info)
            if identity is not None:
                return identity
            if probe_endpoint(info) != "ready":
                return "unknown"
            # Another instance can take the same name and port during the HTTP request.
            return self._verify_apple_endpoint_owner(name, info) or "ready"
        proxy_name, _ = self._resource_names(info.sandbox_id)
        names = [name] if self._network_mode == "open" else [name, proxy_name]
        entries = self._inspect_container_entries(names, timeout=5)
        entry = entries.get(name)
        if entry is None:
            return "gone"
        identity = compare_generation(info, entry.get("Id"))
        if identity is not None:
            return identity
        state = entry.get("State")
        status = state.get("Status") if isinstance(state, dict) else None
        if status in ("exited", "dead"):
            return "stopped"
        if status != "running":
            return "unknown"
        config = entry.get("Config")
        if self._network_mode != "open" and (not isinstance(config, dict) or "Labels" not in config):
            return "unknown"
        labels = (config or {}).get("Labels") or {}
        if labels.get("deerflow.network_mode", "open") != self._network_mode:
            return "incompatible"
        if self._network_mode != "open":
            proxy = entries.get(proxy_name)
            if proxy is None:
                return "incompatible"
            proxy_status = (proxy.get("State") or {}).get("Status")
            if proxy_status in ("exited", "dead"):
                return "incompatible"
            if proxy_status != "running":
                return "unknown"
            # Strict resource inspection raises on a daemon or parsing failure.
            # Only an affirmative policy mismatch permits fenced replacement.
            resource_status = self._restricted_resources_status(info.sandbox_id)
            if resource_status != "compatible":
                return "incompatible" if resource_status == "mismatch" else "unknown"
        return probe_endpoint(info)

    def inspect_runtime(self, sandbox_id: str) -> SandboxInfo | None:
        """Inspect resource identity without requiring a running, healthy sandbox.

        Only an exact runtime missing-resource response returns None. Docker's
        immutable ID can address teardown. On Apple Container only the reusable
        name can address teardown, even when a launch label identifies the instance.
        """
        name = f"{self._container_prefix}-{sandbox_id}"
        entry = self._inspect_container_entries([name], timeout=5).get(name)
        if entry is None:
            return None
        container_id = None
        if self._runtime == "docker":
            container_id = entry.get("Id")
            if not isinstance(container_id, str) or not container_id.strip():
                raise RuntimeError(f"Docker did not report a runtime generation for container {name}")
        host_port = _extract_host_port(entry, 8080, include_stopped=True)
        if self._runtime == "docker":
            config = entry.get("Config") or {}
            labels = config.get("Labels") or {}
            if labels.get("deerflow.network_mode") in {"allowlist", "isolated"} or self._network_mode != "open":
                proxy_name, _ = self._resource_names(sandbox_id)
                proxy = self._inspect_container_entries([proxy_name], timeout=5).get(proxy_name)
                # Missing proxy metadata does not prove the sandbox is absent.
                # Only an observed binding may release a local reservation.
                if host_port is None and proxy is not None:
                    host_port = _extract_host_port(proxy, 8080, include_stopped=True)
        sandbox_host = _normalize_sandbox_host_for_url(os.environ.get("DEER_FLOW_SANDBOX_HOST", "localhost"))
        if container_id:
            with self._pending_cleanup_ports_lock:
                pending = self._pending_cleanup_ports.get(container_id)
                if pending is not None:
                    host_port = pending[1]
        return SandboxInfo(
            sandbox_id=sandbox_id,
            sandbox_url=f"http://{sandbox_host}:{host_port}" if host_port else "",
            container_name=name,
            container_id=container_id,
            apple_generation=_AppleContainerInspection.from_entry(entry).generation if self._runtime == "container" else None,
            created_at=_parse_docker_timestamp(entry.get("Created", "")),
        )

    def is_absent(self, sandbox_id: str) -> bool:
        """Only an explicit missing-container response proves name vacancy."""
        return self.inspect_runtime(sandbox_id) is None

    def discover(self, sandbox_id: str) -> SandboxInfo | None:
        """Discover an existing container by its deterministic name.

        Checks if a container with the expected name is running, retrieves its
        port, and verifies it responds to health checks.

        Args:
            sandbox_id: The deterministic sandbox ID (determines container name).

        Returns:
            SandboxInfo if a container is found and healthy, or a non-adoptable
            SandboxInfo with ``requires_replacement=True`` when its persisted
            restricted-network policy is incompatible. A failed runtime check
            (e.g. transient daemon error) returns None — discovery must not
            adopt a container it cannot verify, and falling through to create
            keeps acquire recoverable instead of hard-failing on a hiccup.
        """
        container_name = f"{self._container_prefix}-{sandbox_id}"

        apple: _AppleContainerInspection | None = None
        try:
            if self._runtime == "container":
                apple = self._inspect_apple_container(container_name)
                running = apple is not None and apple.state == "running"
            else:
                running = self._is_container_running(container_name)
        except RuntimeError as e:
            logger.warning(f"Could not verify container {container_name} during discovery; not adopting it: {e}")
            return None

        if not running:
            return None

        request_headers: dict[str, str] = {}
        restricted_port: int | None = None
        created_at = time.time()
        inspections: dict[str, _ContainerInspection] = {}
        sandbox_inspection: _ContainerInspection | None = None
        if self._runtime == "docker":
            try:
                inspections = self._batch_inspect([container_name], strict=True)
            except RuntimeError as e:
                logger.warning("Could not inspect persisted sandbox %s: %s", sandbox_id, e)
                return None
            sandbox_inspection = inspections.get(container_name)
            if sandbox_inspection is None:
                return None
            persisted_mode = self._persisted_sandbox_mode(sandbox_inspection, sandbox_id)
            if persisted_mode is None:
                logger.warning(
                    "Container %s uses the sandbox name but lacks a compatible DeerFlow identity; leaving it unmanaged",
                    container_name,
                )
                return None
            created_at = sandbox_inspection.created_at
            if persisted_mode != self._network_mode:
                return SandboxInfo(
                    sandbox_id=sandbox_id,
                    sandbox_url="",
                    container_name=container_name,
                    container_id=sandbox_inspection.container_id,
                    created_at=created_at,
                    requires_replacement=True,
                )
            if not self._has_compatible_shell_capacity(sandbox_inspection):
                return SandboxInfo(
                    sandbox_id=sandbox_id,
                    sandbox_url="",
                    container_name=container_name,
                    container_id=sandbox_inspection.container_id,
                    created_at=created_at,
                    requires_replacement=True,
                )

        if self._network_mode != "open":
            proxy_name, _ = self._resource_names(sandbox_id)
            try:
                inspections.update(self._batch_inspect([proxy_name], strict=True))
                resource_status = self._restricted_resources_status(sandbox_id, inspections=inspections)
            except RuntimeError as e:
                logger.warning("Could not verify persisted network policy for sandbox %s: %s", sandbox_id, e)
                return None
            if resource_status != "compatible":
                return SandboxInfo(
                    sandbox_id=sandbox_id,
                    sandbox_url="",
                    container_name=container_name,
                    container_id=sandbox_inspection.container_id if sandbox_inspection else None,
                    created_at=created_at,
                    requires_replacement=True,
                )
            proxy_inspection = inspections.get(proxy_name)
            if proxy_inspection is None or proxy_inspection.host_port is None or proxy_inspection.relay_token is None:
                return None
            restricted_port = proxy_inspection.host_port
            request_headers = {RELAY_AUTH_HEADER: proxy_inspection.relay_token}

        if restricted_port is not None:
            port = restricted_port
        elif sandbox_inspection is not None:
            port = sandbox_inspection.host_port
        else:
            # Read the generation and its published port from the same Apple snapshot.
            if apple is None or apple.generation is None or apple.host_port is None:
                return None
            port = apple.host_port
        if port is None:
            return SandboxInfo(
                sandbox_id=sandbox_id,
                sandbox_url="",
                container_name=container_name,
                container_id=sandbox_inspection.container_id if sandbox_inspection else None,
                created_at=created_at,
                requires_replacement=True,
            )

        sandbox_host = _normalize_sandbox_host_for_url(os.environ.get("DEER_FLOW_SANDBOX_HOST", "localhost"))
        sandbox_url = f"http://{sandbox_host}:{port}"
        readiness_kwargs = {"headers": request_headers} if request_headers else {}
        if not wait_for_sandbox_ready(sandbox_url, timeout=5, **readiness_kwargs):
            return None
        if apple is not None and self._inspect_apple_container(container_name) != apple:
            return None

        return SandboxInfo(
            sandbox_id=sandbox_id,
            sandbox_url=sandbox_url,
            container_name=container_name,
            container_id=sandbox_inspection.container_id if sandbox_inspection else None,
            apple_generation=apple.generation if apple else None,
            created_at=created_at,
            request_headers=request_headers,
        )

    def list_running(self) -> list[SandboxInfo]:
        """Enumerate all running containers matching the configured prefix.

        Uses a single ``docker ps`` call to list container names, then a
        batched ``docker inspect`` calls to retrieve creation timestamp, mode,
        and port mapping. Restricted mode uses a second inspect only for the
        proxies paired with already-identified restricted sandboxes, avoiding
        fabricated resource names for sidecars caught by an overlapping custom
        prefix. Total subprocess calls: 2 in open mode and at most 3 in a
        restricted mode (down from 2N+1 in the naive per-container approach).

        Note: Docker's ``--filter name=`` performs *substring* matching,
        so a secondary ``startswith`` check is applied to ensure only
        containers with the exact prefix are included.

        Containers without a usable port mapping are still included with an
        empty sandbox URL and ``requires_replacement=True`` so startup
        reconciliation can remove them only after ownership fencing.

        Returns an empty list only after an enumeration that succeeded and
        found no matching sandbox. Raises ``RuntimeError`` when the runtime
        cannot be enumerated, and when restricted mode cannot verify a
        sandbox's persisted network policy; callers never mistake either
        failure for an empty fleet.
        """
        # Step 1: enumerate container names via docker ps
        try:
            result = subprocess.run(
                [
                    self._runtime,
                    "ps",
                    "--filter",
                    f"name={self._container_prefix}-",
                    "--format",
                    "{{.Names}}",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if result.returncode != 0:
                stderr = (result.stderr or "").strip()
                raise RuntimeError(f"Failed to list running containers with {self._runtime} ps (returncode={result.returncode}, stderr={stderr or '<empty>'})")
            if not result.stdout.strip():
                return []
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
            raise RuntimeError(f"Failed to list running containers: {e}") from e

        # Filter to names matching our exact prefix (docker filter is substring-based)
        container_names = [name.strip() for name in result.stdout.strip().splitlines() if name.strip().startswith(self._container_prefix + "-")]
        if not container_names:
            return []

        # Step 2: inspect candidate containers before deriving any paired
        # resource names. A custom prefix can overlap the fixed sidecar prefix,
        # and only the inspected role label distinguishes that sidecar from a
        # real sandbox.
        try:
            inspections = self._batch_inspect(container_names, strict=True)
        except RuntimeError as e:
            raise RuntimeError(f"Failed to inspect running sandbox resources: {e}") from e

        persisted_modes: dict[str, str | None] = {}
        for container_name in container_names:
            data = inspections.get(container_name)
            if data is None:
                continue
            sandbox_id = container_name[len(self._container_prefix) + 1 :]
            persisted_modes[container_name] = self._persisted_sandbox_mode(data, sandbox_id) if self._runtime == "docker" else "open"

        if self._network_mode != "open":
            proxy_names = [self._resource_names(name[len(self._container_prefix) + 1 :])[0] for name, persisted_mode in persisted_modes.items() if persisted_mode == self._network_mode]
            if proxy_names:
                try:
                    inspections.update(self._batch_inspect(proxy_names, strict=True))
                except RuntimeError as e:
                    raise RuntimeError(f"Failed to inspect running sandbox proxy resources: {e}") from e

        infos: list[SandboxInfo] = []
        sandbox_host = _normalize_sandbox_host_for_url(os.environ.get("DEER_FLOW_SANDBOX_HOST", "localhost"))
        for container_name in container_names:
            data = inspections.get(container_name)
            if data is None:
                # The container disappeared between ps and inspect. A strict
                # inspect that failed raised above; this is a confirmed absence.
                continue
            sandbox_id = container_name[len(self._container_prefix) + 1 :]
            persisted_mode = persisted_modes.get(container_name)
            if persisted_mode is None:
                # A custom prefix such as ``deer-flow`` also matches the fixed
                # ``deer-flow-netproxy-*`` sidecar names. Inspecting the stable
                # role/id identity excludes them while still allowing legacy
                # open sandboxes to be reported for a fenced mode transition.
                continue
            created_at, host_port = data.created_at, data.host_port
            request_headers: dict[str, str] = {}
            requires_replacement = persisted_mode != self._network_mode or not self._has_compatible_shell_capacity(data)
            if not requires_replacement and self._network_mode != "open":
                proxy_name, _ = self._resource_names(sandbox_id)
                proxy_data = inspections.get(proxy_name)
                try:
                    resource_status = self._restricted_resources_status(sandbox_id, inspections=inspections)
                except RuntimeError as e:
                    # A probe failure proves nothing about the sandbox, so the
                    # enumeration cannot be reported as complete. Omitting it
                    # would let reconciliation drain its grace timer.
                    raise RuntimeError(f"Failed to verify persisted network policy for sandbox {sandbox_id} during enumeration: {e}") from e
                if resource_status != "compatible":
                    requires_replacement = True
                    host_port = None
                else:
                    host_port = proxy_data.host_port if proxy_data is not None else None
                    if proxy_data is not None and proxy_data.relay_token is not None:
                        request_headers = {RELAY_AUTH_HEADER: proxy_data.relay_token}
            elif not requires_replacement and host_port is None:
                # An open-mode container without its published API port cannot
                # be adopted. Report it instead of placing an unusable empty URL
                # in the warm pool.
                requires_replacement = True
            if requires_replacement:
                host_port = None
            sandbox_url = f"http://{sandbox_host}:{host_port}" if host_port else ""

            infos.append(
                SandboxInfo(
                    sandbox_id=sandbox_id,
                    sandbox_url=sandbox_url,
                    container_name=container_name,
                    container_id=data.container_id,
                    created_at=created_at,
                    request_headers=request_headers,
                    requires_replacement=requires_replacement,
                )
            )

        logger.info(f"Found {len(infos)} running sandbox container(s)")
        return infos

    def _remove_restricted_proxy(self, sandbox_id: str) -> None:
        proxy_name, _ = self._resource_names(sandbox_id)
        self._remove_proxy_container(proxy_name)

    def _remove_proxy_container(self, proxy_name: str) -> None:
        self._stop_container(proxy_name)
        # ``--rm`` removes a container after it has run and then stopped, but
        # not one left in Docker's Created state by a failure before start.
        # An explicit remove closes that lifecycle gap and is harmless after a
        # normal stop (Docker reports the already-removed name as not found).
        self._remove_docker_container(proxy_name, force=True)

    def _remove_docker_container(self, identifier: str, *, force: bool = False) -> None:
        command = ["docker", "rm", "-f"] if force else ["docker", "rm"]
        result = subprocess.run(
            [*command, identifier],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        stderr = (result.stderr or "").strip()
        if result.returncode == 0 or _is_no_such_container_error(stderr, identifier):
            return
        removing = re.fullmatch(r"(?:error response from daemon: )?removal of container ([0-9a-f]{64}) is already in progress\.?", stderr, re.IGNORECASE)
        if not removing or removing[1] != identifier:
            raise RuntimeError(f"Failed to remove Docker container {identifier}: {stderr or '<empty>'}")
        # With --rm, stop can return while Docker is still deleting the exact
        # container. Wait only for that deletion, within one overall deadline.
        deadline = time.monotonic() + self._REMOVAL_CONFIRM_TIMEOUT
        while (remaining := deadline - time.monotonic()) > 0:
            if not self._inspect_container_entries([identifier], by_id=True, timeout=remaining):
                return
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        raise RuntimeError(f"Docker has not confirmed removal of container {identifier}")

    def _cleanup_restricted_resources(
        self,
        sandbox_id: str,
        *,
        stop_sandbox: bool = True,
        remove_proxy: bool = True,
        strict: bool = False,
        proxy_state: _RestrictedProxyState | None = None,
        start_token: str | None = None,
    ) -> None:
        """Tear down the restricted sidecar set.

        ``strict=True`` makes any stage failure raise so the caller retains the
        quarantine fence. Best-effort rollback logs stop/remove failures;
        network CLI exceptions can still interrupt it. ``proxy_state`` records
        confirmed proxy removal independently of subsequent network failures,
        and ``start_token`` bounds both the stop and the removal to the attempt
        that carries it; without one, the main container is left to fenced
        replacement.
        """
        _, network_name = self._resource_names(sandbox_id)
        egress_network_name = self._egress_network_name(sandbox_id)
        if stop_sandbox:
            container_name = f"{self._container_prefix}-{sandbox_id}"
            # Every stop is gated on the attempt's token; a caller without one
            # cannot prove which generation holds the name, so the helper leaves
            # the container to fenced replacement instead of stopping by name.
            try:
                self._discard_stopped_restricted_sandbox(
                    sandbox_id,
                    container_name,
                    start_token=start_token,
                    stop=start_token is not None,
                )
            except Exception:
                if strict:
                    raise
                logger.warning(
                    "Failed to discard the sandbox container from a failed start for %s during best-effort cleanup",
                    sandbox_id,
                    exc_info=True,
                )
        if remove_proxy:
            try:
                self._remove_restricted_proxy(sandbox_id)
                if proxy_state is not None:
                    proxy_state.proxy_may_exist = False
            except Exception:
                if strict:
                    raise
                logger.warning(
                    "Failed to remove network proxy for %s during best-effort cleanup",
                    sandbox_id,
                    exc_info=True,
                )
        for current_network_name in (network_name, egress_network_name):
            self._remove_network(current_network_name, strict=strict)

    def _discard_stopped_restricted_sandbox(
        self,
        sandbox_id: str,
        container_name: str,
        *,
        start_token: str | None = None,
        stop: bool = False,
    ) -> None:
        """Discard the restricted sandbox container a failed start left behind.

        ``docker stop`` does not remove a ``--rm`` container that never ran, and
        its deterministic name then keeps the resource set at ``mismatch``: the
        next start refuses before ``docker run``, and the leftover container also
        blocks network removal. The shared labels alone cannot prove provenance,
        because every launch of this sandbox under one policy carries them, so
        the caller passes the attempt's own ``start_token`` and both the stop
        and the removal require a match. Act only on the inspected generation,
        by its immutable ID and without force: the name may already belong to a
        different generation, which must not be stopped or removed. ``stop``
        additionally stops this attempt's own container when it did start, which
        an uncertain ``docker run`` outcome can leave running.
        """
        try:
            entry = self._inspect_container_entries([container_name], timeout=5).get(container_name)
        except RuntimeError:
            if not stop or start_token is None:
                raise
            # An uncertain start can leave the daemon unable to answer a name
            # lookup while the container still exists. The per-attempt token
            # label proves provenance just as well, so resolve the generation
            # by label and keep acting on IDs only.
            logger.warning(
                "Could not inspect sandbox container %s; resolving this start attempt's container by token",
                container_name,
                exc_info=True,
            )
            self._discard_sandbox_attempt_by_start_token(sandbox_id, container_name, start_token)
            return
        if entry is None:
            return
        labels = (entry.get("Config") or {}).get("Labels") or {}
        if not self._labels_match(labels, self._restricted_labels(sandbox_id, "sandbox")):
            logger.warning(
                "Sandbox container %s is not owned by sandbox %s; not stopping or removing it",
                container_name,
                sandbox_id,
            )
            return
        if start_token is None:
            logger.warning(
                "Sandbox container %s has no recorded start attempt to match; not stopping or removing it",
                container_name,
            )
            return
        if labels.get(_START_TOKEN_LABEL) != start_token:
            logger.warning(
                "Sandbox container %s was not created by this start attempt; not stopping or removing it",
                container_name,
            )
            return
        container_id = entry.get("Id")
        if not isinstance(container_id, str) or not container_id:
            logger.warning(
                "Sandbox container %s from a failed start has no runtime generation; not stopping or removing it",
                container_name,
            )
            return
        if (entry.get("State") or {}).get("Running") is not False:
            if not stop:
                # A running or unrecognized container may be adoptable or live;
                # the name alone does not authorize touching it.
                logger.warning(
                    "Sandbox container %s was not stopped by the rollback; retaining it",
                    container_name,
                )
                return
            # Stop this attempt's own generation, not the reusable name, which a
            # later generation may already hold.
            self._stop_and_remove_restricted_container(container_name, container_id)
        else:
            # Remove the inspected generation, not the reusable name, and
            # without force: a container that started after the inspection
            # refuses removal.
            self._remove_docker_container(container_id)
        logger.info("Removed sandbox container %s from a failed restricted start", container_name)

    def _stop_and_remove_restricted_container(self, container_name: str, container_id: str) -> None:
        """Stop this attempt's container by ID, then remove it without force.

        A failed stop must not skip the cleanup chance the pre-token rollback
        had: a non-forced remove still refuses a container that kept running.
        """
        try:
            self._stop_container(container_id)
        except Exception:
            logger.warning(
                "Failed to stop sandbox container %s from a failed start; attempting a non-forced removal",
                container_name,
                exc_info=True,
            )
        self._remove_docker_container(container_id)

    def _discard_sandbox_attempt_by_start_token(self, sandbox_id: str, container_name: str, start_token: str) -> None:
        """Stop and remove a failed start's container when its name cannot be inspected.

        The token label is written when the container is created, so matching it
        proves the container came from this attempt without trusting the name.
        Every matched generation is stopped and removed by its immutable ID.
        """
        result = subprocess.run(
            [
                "docker",
                "ps",
                "-aq",
                # ``ps -q`` truncates IDs to 12 characters, but the removal
                # confirmation below compares the full daemon-side ID.
                "--no-trunc",
                "--filter",
                f"label=deerflow.sandbox_id={sandbox_id}",
                "--filter",
                "label=deerflow.role=sandbox",
                "--filter",
                f"label={_START_TOKEN_LABEL}={start_token}",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Failed to resolve the sandbox container by start token: {(result.stderr or '').strip() or '<empty>'}")
        container_ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not container_ids:
            logger.warning(
                "No container carries the start token of the failed attempt for %s; leaving the name to fenced replacement",
                container_name,
            )
            return
        errors: list[Exception] = []
        for container_id in container_ids:
            try:
                self._stop_and_remove_restricted_container(container_name, container_id)
            except Exception as exc:
                # Keep discarding the remaining token-matched generations; the
                # caller still learns that the teardown was incomplete.
                errors.append(exc)
                logger.warning(
                    "Failed to discard sandbox container %s from a failed start",
                    container_id,
                    exc_info=True,
                )
        if errors:
            raise errors[0]
        logger.info("Removed the sandbox container from a failed restricted start by its attempt token")

    def _remove_network(self, identifier: str, *, strict: bool) -> None:
        result = subprocess.run(
            ["docker", "network", "rm", identifier],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            if strict:
                if not _is_no_such_network_error(stderr, identifier):
                    raise RuntimeError(f"Failed to remove sandbox network {identifier}: {stderr or '<empty>'}")
            elif "not found" not in stderr.lower():
                logger.warning("Failed to remove sandbox network %s: %s", identifier, stderr)

    def _run_proxy_policy_command(self, sandbox_id: str, proxy_name: str, subcommand: str, *args: str) -> subprocess.CompletedProcess[str] | None:
        """Run one proxy control command, returning None when the call raises.

        Timeouts, launch failures and invalid arguments degrade to None so the
        policy helpers keep the same failure contract as a non-zero exit code.
        """
        try:
            return subprocess.run(
                ["docker", "exec", proxy_name, "python", _NETWORK_PROXY_CONTAINER_SCRIPT, subcommand, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
            # TimeoutExpired embeds the full command line in its message,
            # including the request id, so only its class is logged. OSError
            # and ValueError messages describe the failure without the argv.
            # ValueError covers a client-supplied request id with a NUL byte,
            # which subprocess.run rejects before starting docker.
            if isinstance(exc, subprocess.TimeoutExpired):
                detail = type(exc).__name__
            else:
                detail = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "Sandbox network proxy command %s failed for %s: %s",
                subcommand,
                sandbox_id,
                detail,
            )
            return None

    def consume_network_policy_events(self, sandbox_id: str) -> list[dict[str, object]]:
        if self._network_mode != "allowlist" or self._network_config.get("approval", "prompt") != "prompt":
            return []
        proxy_name, _ = self._resource_names(sandbox_id)
        result = self._run_proxy_policy_command(sandbox_id, proxy_name, "pending")
        if result is None:
            return []
        if result.returncode != 0:
            logger.warning("Failed to read sandbox network policy events for %s: %s", sandbox_id, result.stderr.strip())
            return []
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            logger.warning("Sandbox network proxy returned invalid policy events for %s", sandbox_id)
            return []
        return [event for event in payload if isinstance(event, dict)] if isinstance(payload, list) else []

    def deny_pending_network_policy_events(self, sandbox_id: str) -> bool:
        """Atomically deny every unsurfaced proxy event for one sandbox."""
        if self._network_mode != "allowlist" or self._network_config.get("approval", "prompt") != "prompt":
            return True
        proxy_name, _ = self._resource_names(sandbox_id)
        result = self._run_proxy_policy_command(sandbox_id, proxy_name, "deny-pending")
        if result is None:
            return False
        if result.returncode != 0:
            logger.warning("Failed to deny pending sandbox network policy events for %s: %s", sandbox_id, result.stderr.strip())
            return False
        return True

    def decide_network_policy_request(self, sandbox_id: str, request_id: str, decision: str) -> bool:
        if self._network_mode != "allowlist" or decision not in {"deny", "allow_temporary", "allow_sandbox"}:
            return False
        proxy_name, _ = self._resource_names(sandbox_id)
        ttl = int(self._network_config.get("temporary_grant_ttl", 300))
        result = self._run_proxy_policy_command(sandbox_id, proxy_name, "decide", request_id, decision, "--ttl", str(ttl))
        if result is None:
            return False
        return result.returncode == 0

    def _inspect_container_entries(self, container_names: list[str], *, timeout: float = 15, runtime_identity: bool = True, by_id: bool = False) -> dict[str, dict]:
        """Read inspect JSON, accounting for every queried name or exact absence."""
        if not container_names:
            return {}
        command = ["docker", "container", "inspect"] if by_id else [self._runtime, "inspect"]
        try:
            result = subprocess.run(
                [*command, *container_names],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            raise RuntimeError(f"Failed to inspect containers with {self._runtime}") from exc

        missing: set[str] = set()
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            # Deliberate all-or-nothing: one unrecognized stderr line fails the
            # whole batch instead of risking a misread error as absence. Callers
            # like list_running treat this as "reconcile nothing this tick" and
            # retry; do not weaken this into per-container best effort.
            for line in stderr.splitlines():
                absent = {name for name in container_names if _is_no_such_container_error(line, name)}
                if not absent:
                    raise RuntimeError(f"Failed to inspect containers with {self._runtime}: {stderr or '<empty>'}")
                missing.update(absent)
            if not missing:
                raise RuntimeError(f"Failed to inspect containers with {self._runtime}: {stderr or '<empty>'}")

        try:
            payload = json.loads(result.stdout or ("[]" if missing else ""))
        except (json.JSONDecodeError, TypeError) as exc:
            raise RuntimeError("Failed to parse container inspection data") from exc
        if not isinstance(payload, list):
            raise RuntimeError("Container inspection data must be a list")

        entries: dict[str, dict] = {}
        requested = set(container_names)
        for entry in payload:
            if not isinstance(entry, dict):
                raise RuntimeError("Invalid container inspection entry")
            if by_id:
                name = entry.get("Id")
            else:
                if self._runtime == "docker" or not runtime_identity:
                    raw_name = entry.get("Name")
                    name = raw_name.lstrip("/") if isinstance(raw_name, str) else ""
                else:
                    config = entry.get("configuration")
                    name = config.get("id") if isinstance(config, dict) else None
                    if entry.get("id", name) != name:
                        raise RuntimeError("Apple Container inspection returned conflicting names")
            if not isinstance(name, str) or name not in requested or name in entries or name in missing:
                raise RuntimeError("Container inspection returned an unexpected or duplicate resource")
            entries[name] = entry
        if requested != entries.keys() | missing:
            raise RuntimeError("Container inspection did not account for every requested resource")
        return entries

    def _batch_inspect(self, container_names: list[str], *, strict: bool = False) -> dict[str, _ContainerInspection]:
        """Batch-inspect creation, port, generation and policy metadata.

        Exact missing resources are omitted. Strict callers propagate query and
        parse failures; best-effort enumeration logs them and returns no entries.
        """
        try:
            # Apple configuration.id establishes raw resource presence, but its
            # port/policy schema is not Docker's. Preserve the legacy Name-based
            # batch path rather than misclassifying those entries for teardown.
            entries = self._inspect_container_entries(container_names, runtime_identity=False)
        except RuntimeError as exc:
            if strict:
                raise
            logger.warning("Failed to batch-inspect containers: %s", exc)
            return {}

        out: dict[str, _ContainerInspection] = {}
        for name, entry in entries.items():
            created_at = _parse_docker_timestamp(entry.get("Created", ""))
            host_port = _extract_host_port(entry, 8080)
            config = entry.get("Config") or {}
            network_settings = entry.get("NetworkSettings") or {}
            max_shell_sessions: int | None = None
            configured_shell_sessions = _extract_container_environment(config, "MAX_SHELL_SESSIONS")
            if configured_shell_sessions is not None:
                try:
                    parsed_shell_sessions = int(configured_shell_sessions)
                    if parsed_shell_sessions > 0:
                        max_shell_sessions = parsed_shell_sessions
                    else:
                        max_shell_sessions = 0
                except ValueError:
                    max_shell_sessions = 0
            out[name] = _ContainerInspection(
                created_at=created_at,
                host_port=host_port,
                labels={str(key): str(value) for key, value in (config.get("Labels") or {}).items()},
                image=str(config.get("Image") or ""),
                networks=frozenset(str(value) for value in (network_settings.get("Networks") or {})),
                relay_token=_extract_container_environment(config, RELAY_TOKEN_ENV),
                max_shell_sessions=max_shell_sessions,
                max_bash_sessions=_parse_bash_capacity(config),
                container_id=entry.get("Id") if isinstance(entry.get("Id"), str) and entry.get("Id") else None,
            )
        return out

    # ── Container operations ─────────────────────────────────────────────

    def _start_container(
        self,
        container_name: str,
        port: int,
        extra_mounts: list[tuple[str, str, bool]] | None = None,
        *,
        config_mount_exclusion_root: str | None = None,
        network_override: str | None = None,
        publish_port: bool = True,
        extra_environment: dict[str, str] | None = None,
        labels: dict[str, str] | None = None,
        on_spawn_failure: Callable[[], bool] | None = None,
    ) -> str:
        """Start a new container.

        Args:
            container_name: Name for the container.
            port: Host port to map to container port 8080.
            extra_mounts: Additional volume mounts.
            config_mount_exclusion_root: Config-level mounts at or below this
                container root are omitted for this container only.
            on_spawn_failure: Release the open-mode reservation when the CLI
                itself could not start. A later I/O error leaves the port owned.

        Returns:
            The container ID.

        Raises:
            RuntimeError: If container fails to start.
            subprocess.TimeoutExpired: If the runtime CLI does not start the
                container within the start timeout. The port reservation is
                left in place, and the propagated exception carries only the
                runtime and subcommand because callers persist and publish it.
        """
        cmd = [self._runtime, "run"]

        # Docker-only security hardening. The sandbox container executes
        # untrusted, model-authored code, so it must not run with the
        # daemon's permissive defaults: all Linux capabilities are dropped
        # except a small compatibility set needed across supported AIO image
        # startup/runtime paths, privilege escalation (setuid/sudo) is blocked,
        # and CPU/memory/PID footprints are bounded so one runaway sandbox
        # cannot exhaust the host or fork-bomb it. Each knob has an env
        # escape hatch documented in backend/docs/CONFIGURATION.md. Apple
        # Container's CLI does not support these flags, so they are
        # Docker-only.
        if self._runtime == "docker":
            # Supported shipped/recommended AIO images start as root, create
            # the gem account at runtime, chown -R /opt/jupyter, and drop to
            # that user via su. CHOWN/SETUID/SETGID cover that ownership
            # handoff. FOWNER is specifically required by the newer 1.11.x
            # startup path (regression-tested against 1.11.0), which chmods
            # /run/user/1000 after capabilities are dropped. Images that do
            # not perform that chmod do not need FOWNER; DeerFlow deliberately
            # keeps this compatibility allowlist version-agnostic instead of
            # guessing from mutable tags/digests or arbitrary custom images.
            # The root nginx master also writes gem-owned logs under
            # /var/log/nginx, which requires DAC_OVERRIDE — without it nginx
            # dies with "open() .../access.log failed (13: Permission denied)"
            # on every start (a runtime need, not just startup). Dropping ALL
            # of these can make root-initialized images fail before readiness.
            # no-new-privileges stays: it only blocks *gaining* privileges
            # through exec, it does not revoke the capabilities added here,
            # and su from the already-root entrypoint does not need to gain
            # anything. Everything else (NET_RAW, SYS_PTRACE, ...) stays
            # dropped, which is the bulk of the attack-surface reduction.
            # A pre-initialized non-root image that needs none of these
            # compatibility capabilities should opt out with
            # DEER_FLOW_SANDBOX_IMAGE_STARTUP_CAPS=0 (see CONFIGURATION.md).
            # That switch drops the whole set; it is intentionally not used
            # to infer or trim individual capabilities for older/custom root-
            # initialized images that may still need the remaining entries.
            if _env_flag_disabled("DEER_FLOW_SANDBOX_IMAGE_STARTUP_CAPS"):
                cmd.extend(["--cap-drop=ALL", "--security-opt", "no-new-privileges"])
            else:
                cmd.extend(
                    [
                        "--cap-drop=ALL",
                        "--cap-add=CHOWN",
                        "--cap-add=FOWNER",
                        "--cap-add=SETUID",
                        "--cap-add=SETGID",
                        "--cap-add=DAC_OVERRIDE",
                        "--security-opt",
                        "no-new-privileges",
                    ]
                )

            # The shipped AIO image runs a Chromium-based browser that does
            # not start under Docker's default seccomp profile — its upstream
            # quick-start always passes seccomp=unconfined and the upstream
            # FAQ documents the browser failing under the default profile
            # (Chromium needs namespace-related syscalls). Keep that option
            # as the default so the shipped image keeps working. Two ways to
            # tighten it for a known image:
            #   DEER_FLOW_SANDBOX_SECCOMP_PROFILE=/path/to/profile.json
            #       → use a restricted, Chromium-compatible profile instead
            #         (Docker's default profile plus the needed syscalls);
            #   DEER_FLOW_SANDBOX_SECCOMP_UNCONFINED=0
            #       → fall back to Docker's default profile, only for images
            #         verified to start and pass their browser checks with it.
            seccomp_profile = os.environ.get("DEER_FLOW_SANDBOX_SECCOMP_PROFILE", "").strip()
            if seccomp_profile:
                cmd.extend(["--security-opt", f"seccomp={seccomp_profile}"])
            elif not _env_flag_disabled("DEER_FLOW_SANDBOX_SECCOMP_UNCONFINED"):
                cmd.extend(["--security-opt", "seccomp=unconfined"])
            else:
                # The documented opt-out must actually enable Docker's
                # built-in filtering: merely omitting the option would
                # inherit the daemon's configured default, which can itself
                # be unconfined or a custom profile.
                # https://docs.docker.com/reference/cli/docker/container/run/#optional-security-options---security-opt
                cmd.extend(["--security-opt", "seccomp=builtin"])

            if memory := _docker_resource_limit("DEER_FLOW_SANDBOX_MEMORY", _DEFAULT_SANDBOX_MEMORY):
                cmd.extend(["--memory", memory])
            if cpus := _docker_resource_limit("DEER_FLOW_SANDBOX_CPUS", _DEFAULT_SANDBOX_CPUS):
                cmd.extend(["--cpus", cpus])
            if pids_limit := _docker_resource_limit("DEER_FLOW_SANDBOX_PIDS_LIMIT", _DEFAULT_SANDBOX_PIDS_LIMIT):
                cmd.extend(["--pids-limit", pids_limit])

            # No --user is forced by default: the default AIO sandbox image
            # is upstream-built and its runtime user is not pinned here, and
            # a wrong user would break the sandbox server's home-directory
            # assumptions. Deployments that know their image's user (and the
            # UID/GID ownership of its mounts) can pass it through.
            if container_user := os.environ.get("DEER_FLOW_SANDBOX_CONTAINER_USER", "").strip():
                cmd.extend(["--user", container_user])

            # Default: the daemon's default network (unchanged behavior).
            # Point this at a dedicated, egress-controlled Docker network so
            # sandbox traffic can be filtered by that network's policy —
            # otherwise sandbox code can reach internal networks and cloud
            # metadata endpoints directly, bypassing the gateway's SSRF
            # protections.
            network = network_override
            if network is None:
                network = os.environ.get("DEER_FLOW_SANDBOX_NETWORK", "").strip()
            if network:
                # Validate the *effective* target: Docker accepts the extended
                # "name=<network>" long syntax in addition to plain names and
                # network IDs, and "name=host" / "name=none" attach exactly
                # like the bare words while dodging a raw-string check.
                target = _effective_docker_network_target(network)
                if target == "host" or target.startswith("container:"):
                    # Docker discards -p/--publish in host mode and
                    # container:<name> shares another container's network
                    # namespace, so either one voids the hardened bind below
                    # and re-exposes the unauthenticated sandbox exec API on
                    # the host's interfaces. Refuse instead of silently
                    # losing the bind.
                    # https://docs.docker.com/engine/network/drivers/host/
                    raise RuntimeError(
                        f"DEER_FLOW_SANDBOX_NETWORK={network!r} resolves to the {target.split(':', 1)[0]!r} network, "
                        "which would void the sandbox port bind (Docker drops -p/--publish in host mode and shares "
                        "the network namespace for container:<name>). Use a dedicated egress-controlled bridge "
                        "network instead."
                    )
                if target == "none":
                    # The none driver gives the container only a loopback
                    # interface, so the published sandbox HTTP API cannot
                    # receive traffic: readiness would time out (60s), the
                    # container would be destroyed, and every acquisition
                    # would fail. Refuse at start-up with a clear message
                    # instead of failing opaquely on first use.
                    # https://docs.docker.com/engine/network/drivers/none/
                    raise RuntimeError(
                        f"DEER_FLOW_SANDBOX_NETWORK={network!r} resolves to the 'none' network, which leaves the "
                        "container loopback-only, so the published sandbox API port cannot receive traffic (readiness "
                        "would time out and every acquisition would fail). Use a dedicated egress-controlled bridge "
                        "network instead."
                    )
                # Pass the raw value through: custom names, network IDs, and
                # the legit name=<custom-net> long form all keep working.
                cmd.extend(["--network", network])

        cmd.extend(["--rm", "-d"])
        if publish_port:
            if self._runtime == "docker":
                port_mapping = f"{_resolve_docker_bind_host()}:{port}:8080"
            else:
                port_mapping = f"{port}:8080"
            cmd.extend(["-p", port_mapping])
        cmd.extend(["--name", container_name])

        if labels:
            for key, value in labels.items():
                cmd.extend(["--label", f"{key}={value}"])

        # Environment variables
        for key, value in self._environment.items():
            cmd.extend(["-e", f"{key}={value}"])
        for key, value in (extra_environment or {}).items():
            cmd.extend(["-e", f"{key}={value}"])

        # Config-level volume mounts. A policy-scoped skills view owns its
        # complete container subtree; keeping a more-specific config mount
        # would let Docker overlay an excluded skill inside that view.
        exclusion_root = None
        if config_mount_exclusion_root is not None:
            exclusion_root = posixpath.normpath(config_mount_exclusion_root.rstrip("/") or "/")

        for mount in self._config_mounts:
            mount_path = posixpath.normpath(str(mount.container_path).rstrip("/") or "/")
            if exclusion_root is not None and (mount_path == exclusion_root or mount_path.startswith(exclusion_root.rstrip("/") + "/")):
                logger.info(
                    "Skipping config mount inside policy-scoped skills root: %s",
                    mount.container_path,
                )
                continue
            cmd.extend(
                _format_container_mount(
                    self._runtime,
                    mount.host_path,
                    mount.container_path,
                    mount.read_only,
                )
            )

        # Extra mounts (thread-specific, skills, etc.)
        if extra_mounts:
            for host_path, container_path, read_only in extra_mounts:
                cmd.extend(
                    _format_container_mount(
                        self._runtime,
                        host_path,
                        container_path,
                        read_only,
                    )
                )

        cmd.append(self._image)

        log_cmd = _format_container_command_for_log(_redact_container_command_for_log(cmd))
        logger.info(f"Starting container using {self._runtime}: {log_cmd}")

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                timeout=self._START_TIMEOUT_SECONDS,
            )
        except (FileNotFoundError, PermissionError):
            if on_spawn_failure is not None:
                on_spawn_failure()
            raise
        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to start container using {self._runtime}: {e.stderr}")
            raise RuntimeError(f"Failed to start sandbox container: {e.stderr}")
        except subprocess.TimeoutExpired as exc:
            # The CLI may have created the container before it wedged, so keep
            # the port reservation and re-raise. This exception becomes the run
            # error message that is persisted and published to clients, so
            # replace its argv with the runtime and subcommand: the full command
            # contains bind-mount host paths, and only the server log keeps it
            # (with environment values redacted). Clear the captured output too
            # so serializing the exception object cannot expose it either.
            logger.error(
                "Timed out after %ss starting container using %s: %s",
                self._START_TIMEOUT_SECONDS,
                self._runtime,
                log_cmd,
            )
            exc.cmd = [self._runtime, "run"]
            exc.args = (exc.cmd, exc.timeout)
            exc.output = None
            exc.stderr = None
            raise

        container_id = result.stdout.strip()
        logger.info(f"Started container {container_name} (ID: {container_id}) using {self._runtime}")
        return container_id

    def _stop_container(self, container_id: str) -> None:
        """Stop a container (--rm ensures automatic removal).

        The timeout bounds the worst case independently of the ownership layer.
        The teardown lease keeps a peer from re-acquiring the container while
        this runs, but that exclusion is a lease and can lapse (a store outage
        longer than the TTL); an unbounded ``docker stop`` against a wedged
        daemon could then outlive it and land on a peer's live container — #4206.
        Bounding the stop caps how long that exposure can last even when the
        store is perfectly healthy.
        """
        try:
            subprocess.run(
                [self._runtime, "stop", container_id],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                timeout=self._STOP_TIMEOUT_SECONDS,
            )
            logger.info(f"Stopped container {container_id} using {self._runtime}")
        except subprocess.TimeoutExpired:
            # Deliberately not swallowed like a CalledProcessError: the container
            # may still be running, so the caller must not report a clean stop.
            logger.error(f"Timed out after {self._STOP_TIMEOUT_SECONDS}s stopping container {container_id} using {self._runtime}")
            raise
        except subprocess.CalledProcessError as e:
            logger.warning(f"Failed to stop container {container_id}: {e.stderr}")
            if not _is_no_such_container_error(e.stderr or "", container_id):
                raise

    def _inspect_apple_container(self, name: str) -> _AppleContainerInspection | None:
        entry = self._inspect_container_entries([name], timeout=5).get(name)
        return _AppleContainerInspection.from_entry(entry) if entry is not None else None

    def _is_container_running(self, container_name: str, *, apple_generation: str | None = None) -> bool:
        """Check if a named container is currently running.

        This enables cross-process container discovery — any process can detect
        containers started by another process via the deterministic container name.

        Raises:
            RuntimeError: If the container runtime cannot answer the inspect
                query. A failed check is intentionally distinct from a
                definitive "container does not exist" result so callers do not
                destroy healthy containers during transient Docker/Container
                daemon failures.
        """
        if self._runtime == "container":
            current = self._inspect_apple_container(container_name)
            return current is not None and current.state == "running" and (apple_generation is None or current.generation == apple_generation)
        try:
            result = subprocess.run(
                [self._runtime, "inspect", "-f", "{{.State.Running}}", container_name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Timed out checking container {container_name}") from exc

        if result.returncode == 0:
            return result.stdout.strip().lower() == "true"
        if _is_no_such_container_error(result.stderr, container_name):
            return False
        raise RuntimeError(f"Failed to inspect container {container_name}: {result.stderr.strip()}")
