import ipaddress
import logging
import math
import re
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from deerflow.config._boolean_guards import reject_boolean
from deerflow.config.reload_boundary import format_field_description

logger = logging.getLogger(__name__)

SandboxOwnershipType = Literal["memory", "redis"]
SandboxOverflowPolicy = Literal["wait", "reject", "burst"]
SandboxNetworkMode = Literal["open", "isolated", "allowlist"]
SandboxNetworkApproval = Literal["deny", "prompt"]

# Redis converts relative PX values to absolute Unix-millisecond timestamps.
# Reserving half the signed range for that timestamp keeps accepted TTLs usable
# without making config validation depend on the current clock.
_REDIS_MAX_SAFE_TTL_MILLISECONDS = (2**63 - 1) // 2


def is_local_sandbox_use(use: object) -> bool:
    """Identify the built-in local provider by short ID or class path."""
    if not isinstance(use, str):
        return False
    # Local import avoids an import-time cycle with `deerflow.sandbox`.
    from deerflow.sandbox.catalog import is_local_namespace_module, resolve_sandbox_descriptor

    descriptor = resolve_sandbox_descriptor(use)
    if descriptor is not None:
        return descriptor.id == "local"
    module_path, separator, _attr_name = use.strip().partition(":")
    return bool(separator) and is_local_namespace_module(module_path)


def normalize_container_path(value: str) -> str:
    """Strip trailing slashes from a container mount/virtual path.

    LocalSandboxProvider normalizes when building path mappings, but the tool
    path gates compare the configured value as-is; one spelling at config load
    keeps both layers in agreement. An empty result (the container root or a
    blank value) cannot be expressed in the gates and is rejected instead.
    """
    normalized = value.rstrip("/")
    if not normalized:
        raise ValueError("container_path must be a non-empty mount point below the container root")
    return normalized


class SandboxNetworkConfig(BaseModel):
    """Outbound network policy for locally managed AIO sandboxes."""

    model_config = ConfigDict(hide_input_in_errors=True)

    mode: SandboxNetworkMode = Field(
        default="open",
        description="open keeps the current Docker networking behavior; isolated denies all egress; allowlist permits configured domains and optional runtime approval.",
    )
    allow_domains: list[str] = Field(
        default_factory=list,
        description="Exact domains or leading-wildcard domains (for example *.pythonhosted.org) allowed in allowlist mode.",
    )
    approval: SandboxNetworkApproval = Field(
        default="prompt",
        description="Whether a denied public HTTP(S) destination may ask an interactive user for a temporary or sandbox-lifetime grant.",
    )
    temporary_grant_ttl: int = Field(
        default=300,
        ge=30,
        le=3600,
        description="Lifetime in seconds for the temporary approval choice.",
    )

    @field_validator("temporary_grant_ttl", mode="before")
    @classmethod
    def _reject_boolean_temporary_grant_ttl(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")

    proxy_image: str = Field(
        default="ghcr.io/bytedance/deer-flow-sandbox-network-proxy:latest",
        min_length=1,
        description="Managed Python runtime image used for the trusted network-policy sidecar.",
    )

    @field_validator("allow_domains")
    @classmethod
    def _normalize_allow_domains(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for idx, raw in enumerate(values):
            value = raw.strip().lower().rstrip(".")
            suffix = value[2:] if value.startswith("*.") else value
            if not value or value == "*" or not suffix or "://" in value or "/" in value or ":" in value or "*" in suffix or suffix.startswith(".") or suffix.endswith("."):
                raise ValueError(f"invalid sandbox network allowlist domain at index {idx}")
            ascii_suffix: str | None = None
            try:
                ascii_suffix = suffix.encode("idna").decode("ascii")
            except UnicodeError:
                ascii_suffix = None
            if ascii_suffix is None:
                raise ValueError(f"invalid sandbox network allowlist domain at index {idx}")
            is_ip = False
            try:
                ipaddress.ip_address(suffix)
                is_ip = True
            except ValueError:
                is_ip = False
            if is_ip:
                raise ValueError(f"invalid sandbox network allowlist domain at index {idx}")
            labels = ascii_suffix.split(".")
            if (
                len(labels) < 2
                or len(ascii_suffix) > 253
                or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") or any(not (char.isascii() and (char.isalnum() or char == "-")) for char in label) for label in labels)
            ):
                raise ValueError(f"invalid sandbox network allowlist domain at index {idx}")
            canonical = ("*." if value.startswith("*.") else "") + ascii_suffix
            if canonical not in seen:
                seen.add(canonical)
                normalized.append(canonical)
        return normalized


def parse_cluster_node(address: str) -> tuple[str, int]:
    match = re.fullmatch(r"(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9._-]+):([0-9]{1,5})", address)
    if not match or not 1 <= int(match[2]) <= 65535:
        raise ValueError("redis_cluster_nodes entries must be host:port or [IPv6]:port")
    host = match[1]
    if host.startswith("["):
        host = str(ipaddress.IPv6Address(host[1:-1]))
    return host, int(match[2])


def validate_cluster_redis_url(url: str) -> None:
    raw_scheme = url.partition("://")[0] if "://" in url else ""
    seed = urlsplit(url)
    if raw_scheme not in {"redis", "rediss"} or not seed.hostname or seed.port == 0 or seed.fragment:
        raise ValueError("cluster redis_url requires a redis:// or rediss:// seed host")
    options = parse_qs(seed.query, keep_blank_values=True)
    if seed.path not in {"", "/", "/0"} or any(db != "0" for db in options.get("db", [])):
        raise ValueError("Redis Cluster supports database 0 only")
    # redis-py gives URL query parameters precedence over client kwargs.
    if options.keys() & {"decode_responses", "socket_timeout", "socket_connect_timeout", "read_from_replicas", "load_balancing_strategy"}:
        raise ValueError("cluster redis_url cannot override ownership read routing, decoding or socket timeouts")


class SandboxOwnershipConfig(BaseModel):
    """Configuration for cross-instance sandbox container ownership (#4206).

    Gateway instances share sandbox containers but each keeps its own in-memory
    warm pool. Without shared ownership state, one instance's reconciliation
    adopts another's live container and later idle-destroys it. This selects
    where that ownership state lives.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    type: SandboxOwnershipType = Field(
        default="memory",
        description=(
            "Sandbox ownership store backend. 'memory' keeps ownership in-process (single-instance deployments only, where cross-instance adoption cannot occur). "
            "'redis' shares ownership across gateway instances and is required for load-balanced / multi-worker deployments that share a container backend."
        ),
    )
    redis_url: str | None = Field(
        default=None,
        description="Redis endpoint or cluster seed URL. Falls back to DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL, DEER_FLOW_STREAM_BRIDGE_REDIS_URL, then REDIS_URL. Standalone also defaults to redis://localhost:6379/0.",
    )
    redis_mode: Literal["standalone", "cluster"] = Field(default="standalone", description="startup-only: Redis topology for sandbox ownership and E2B capacity.")
    redis_cluster_nodes: list[str] = Field(default_factory=list, description="startup-only: Additional Redis Cluster discovery seeds (host:port or [IPv6]:port).")

    renewal_interval_seconds: float = Field(
        default=30.0,
        gt=0,
        allow_inf_nan=False,
        description=(
            "How often an owning instance refreshes its leases. The lease TTL is derived from this (interval x ttl_multiplier), so ownership liveness is independent of sandbox.idle_timeout: "
            "renewal keeps running even when idle cleanup is disabled (idle_timeout: 0)."
        ),
    )
    ttl_multiplier: float = Field(
        default=4.0,
        ge=2,
        allow_inf_nan=False,
        description="Lease TTL as a multiple of renewal_interval_seconds. At least 2, so a single missed renewal (slow host, brief Redis blip) cannot expire a live owner's lease. Default 4 tolerates three consecutive misses.",
    )

    @field_validator("renewal_interval_seconds", "ttl_multiplier", mode="before")
    @classmethod
    def _reject_boolean_ownership_settings(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="a number")

    key_prefix: str = Field(
        default="deerflow:sandbox:owner",
        description="Redis key prefix for ownership leases. Only applies to the redis ownership type.",
    )

    @model_validator(mode="after")
    def validate_redis_topology(self) -> "SandboxOwnershipConfig":
        if self.redis_mode == "cluster":
            if self.type != "redis":
                raise ValueError("redis_mode: cluster requires sandbox.ownership.type: redis")
            if self.redis_url is not None:
                validate_cluster_redis_url(self.redis_url)
            for node in self.redis_cluster_nodes:
                parse_cluster_node(node)
        elif self.redis_cluster_nodes:
            raise ValueError("redis_cluster_nodes requires redis_mode: cluster")
        return self

    @property
    def cluster_nodes(self) -> list[str] | None:
        """An empty list enables cluster discovery from the seed URL alone."""
        return self.redis_cluster_nodes if self.redis_mode == "cluster" else None

    @model_validator(mode="after")
    def validate_lease_ttl(self) -> "SandboxOwnershipConfig":
        lease_ttl_seconds = self.renewal_interval_seconds * self.ttl_multiplier
        if not math.isfinite(lease_ttl_seconds):
            raise ValueError("sandbox.ownership lease TTL must be finite")
        if self.type == "redis":
            lease_ttl_milliseconds = lease_ttl_seconds * 1000
            if lease_ttl_milliseconds < 1:
                raise ValueError("sandbox.ownership Redis lease TTL must be at least 1 millisecond")
            if lease_ttl_milliseconds > _REDIS_MAX_SAFE_TTL_MILLISECONDS:
                raise ValueError("sandbox.ownership Redis lease TTL must fit the signed 64-bit millisecond range with absolute-expiry headroom")
        return self


class VolumeMountConfig(BaseModel):
    """Configuration for a volume mount."""

    model_config = ConfigDict(hide_input_in_errors=True)

    host_path: str = Field(
        ...,
        description=(
            "Source path for the mount. Resolution depends on the active provider: "
            "``LocalSandboxProvider`` checks this path from the gateway process — in "
            "``make dev`` that is the host machine, but in Docker deployments "
            "(``make up`` / docker-compose) it is the path *inside* the "
            "``deer-flow-gateway`` container, so the host directory must also be "
            "bind-mounted into the gateway service for the mount to take effect. "
            "``AioSandboxProvider`` (DooD) passes this value straight to ``docker -v`` "
            "for the sandbox container, where it is resolved by the host Docker daemon "
            "from the host machine's perspective."
        ),
    )
    container_path: str = Field(..., description="Path inside the container")
    read_only: bool = Field(default=False, description="Whether the mount is read-only")

    @field_validator("container_path")
    @classmethod
    def _normalize_container_path(cls, value: str) -> str:
        # Keep a natural "/mnt/reports/" spelling from producing a mount the
        # tool gates reject with a confusing PermissionError.
        return normalize_container_path(value)


class BwrapCgroupConfig(BaseModel):
    """Optional cgroup v2 limits applied through a systemd transient scope."""

    enabled: bool = Field(default=True, description="Apply the configured limits through systemd-run --user --scope.")
    memory_max: str | None = Field(default=None, description="systemd MemoryMax value, for example 2G or 512M.")
    pids_max: int | None = Field(default=None, ge=1, description="systemd TasksMax value.")
    cpu_max: str | None = Field(
        default=None,
        description="CPU limit as '<quota> <period>' (for example '200000 100000'), a percentage such as '200%', or 'max'.",
    )
    model_config = ConfigDict(extra="forbid")

    @field_validator("memory_max")
    @classmethod
    def _validate_memory_max(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("sandbox.bwrap.cgroup.memory_max must not be blank")
        return value.strip() if value is not None else None

    @field_validator("cpu_max")
    @classmethod
    def _validate_cpu_max(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if normalized == "max" or re.fullmatch(r"\d+(?:\.\d+)?%", normalized):
            return normalized
        parts = normalized.split()
        if len(parts) == 2 and all(part.isdigit() for part in parts) and int(parts[0]) > 0 and int(parts[1]) > 0:
            period = int(parts[1])
            if not 1000 <= period <= 1_000_000:
                raise ValueError("sandbox.bwrap.cgroup.cpu_max period must be between 1ms and 1s (1000-1000000 microseconds)")
            return normalized
        raise ValueError("sandbox.bwrap.cgroup.cpu_max must be '<quota> <period>', a percentage, or 'max'")


class BwrapSandboxConfig(BaseModel):
    """Linux bubblewrap provider options."""

    share_network: bool = Field(default=False, description="Share the host network namespace. Disabled by default.")
    cgroup: BwrapCgroupConfig | None = Field(default=None, description="Optional cgroup v2 limits via systemd-run.")
    model_config = ConfigDict(extra="forbid")


class SandboxConfig(BaseModel):
    """Config section for a sandbox.

    Common options:
        use: Class path of the sandbox provider (required)
        options: Startup-only provider-specific configuration namespace for
            new, external, and migrated sandbox providers (default: {}).

    AioSandboxProvider, BoxliteProvider, E2BSandboxProvider, OpenSandboxProvider, and
    LocalSandboxProvider shared options:
        image: Sandbox image to use (Docker/AIO, BoxLite OCI, or OpenSandbox image)
        replicas: Positive provider capacity. E2B shares it across Gateway
            workers when ownership uses Redis; other modes/providers keep
            process-local accounting.
        idle_timeout: Idle timeout in seconds before released warm sandboxes/VMs are stopped (default: 600 = 10 minutes). Set to 0 to disable.
        environment: Environment variables to inject into the sandbox (values starting with $ are
            resolved from host env when config is loaded; providers use them verbatim). Injected
            entries bypass the env-policy scrubber as operator-authorized values.

    BoxliteProvider specific options:
        health_check_skip_seconds: Optional reclaim-time skip window in seconds for recently released warm VMs. Default behavior is 0.0 = always validate before reuse.

    AioSandboxProvider specific options:
        port: Base port for sandbox containers (default: 8080)
        container_prefix: Prefix for container names (default: deer-flow-sandbox)
        auto_restart: Replace crashed cached containers before reuse (default: true).
        mounts: List of volume mounts to share directories with the container
        thread_data_mounts: Override whether thread data is already visible to
            the sandbox through shared mounts. Omit to auto-detect from the backend.
        provisioner_api_key: API key sent to the provisioner service.
        provisioner_url: Base URL of the sandbox provisioner. A non-empty value
            selects remote provisioner mode instead of local containers.

    AioSandboxProvider and E2BSandboxProvider shared options:
        ownership: Cross-instance sandbox ownership store (memory | redis). Multi-instance
            deployments sharing a sandbox backend need redis; see SandboxOwnershipConfig.

    OpenSandboxProvider specific options:
        api_key, domain, protocol, request_timeout, use_server_proxy: OpenSandbox
            management and execd connection settings.
        secure_access: Ask OpenSandbox to require a per-sandbox access token on
            sandbox endpoints (default: false). Needs a Kubernetes runtime in
            ingress gateway mode; other servers reject the create with 400.
        resource, resource_requests: Sandbox limits and requests as maps of
            resource names to quantities, e.g. {cpu: "2", memory: 4Gi}. Without
            resource, the SDK default of 1 CPU / 2Gi applies.
        thread_workspace: Keep a thread's /mnt/user-data on a PVC named
            <claim_prefix><sandbox id>: {size: 2Gi, storage_class, claim_prefix}.
            Unset = off. Thread deletion empties the claim; OpenSandbox never
            deletes claims. Kubernetes, non-pooled sandboxes only.
        ready_timeout: Create/readiness deadline in seconds (default: 30).
        sandbox_timeout: Remote lifetime in seconds (default: 14400); 0 requires
            explicit provider cleanup.

    BoxdSandboxProvider specific options:
        boxd_api_key, org, region: boxd credentials and placement
            (``BOXD_API_KEY`` is the fallback for ``boxd_api_key``).
        vcpu, memory, from_snapshot, auto_suspend_timeout, ready_timeout,
            name_prefix, labels: machine shape, readiness deadline and naming.

    VeFaaSSandboxProvider specific options:
        vefaas: Optional nested mapping (or flat fields on ``sandbox``) holding
            ``region``, ``endpoint``, ``function_id``, ``sandbox_base_url``,
            ``access_key`` / ``secret_key`` / ``session_token`` (or ``*_env``),
            ``sandbox_access_token``, ``cpu_milli``, ``memory_mb``,
            ``timeout_minutes``, ``ready_timeout``, ``request_timeout``,
            ``allow_insecure_http``, ``command``, ``tos_mount``, ``metadata``,
            ``snapshot_id``, ``pause_on_idle``, ``auto_pause``,
            ``snapshot_on_idle``, ``snapshot_type``, ``snapshot_retention_days``,
            ``snapshot_timeout``, ``max_snapshots_per_sandbox``,
            ``precache_images``, and ``precache_on_startup``.
    """

    use: str = Field(
        ...,
        description="Class path of the sandbox provider (e.g. deerflow.sandbox.local:LocalSandboxProvider)",
    )
    allow_host_bash: bool = Field(
        default=False,
        deprecated=True,
        description="Legacy setting accepted for compatibility. Bash requires an isolated sandbox provider.",
    )

    @field_validator("allow_host_bash")
    @classmethod
    def _warn_legacy_host_bash(cls, value: bool, info: ValidationInfo) -> bool:
        if value and is_local_sandbox_use(info.data.get("use", "")):
            logger.warning("LocalSandboxProvider ignores deprecated sandbox.allow_host_bash. To run Bash commands, select an isolated sandbox provider such as AioSandboxProvider via sandbox.use and remove sandbox.allow_host_bash.")
        return value

    prewarm: bool = Field(
        default=False,
        description=(
            "Start a sandbox provider acquire in parallel with the first model call when the user input contains a strong sandbox-use signal, "
            "for providers whose catalog capability declares `supports_prewarm` (currently the built-in `aio` and `vefaas` providers). "
            "Disabled by default; ignored by other sandbox providers."
        ),
    )
    prewarm_max_concurrent: int = Field(
        default=1,
        ge=1,
        description=("Maximum pending or ready-but-unused sandbox prewarms per provider instance in this process. When full, skip speculation without delaying foreground tools. This is not a total container or deployment-wide limit."),
    )
    image: str | None = Field(
        default=None,
        description="Sandbox image to use (Docker/AIO, BoxLite OCI, or OpenSandbox image)",
    )
    port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="Base port for sandbox containers",
    )
    replicas: int | None = Field(
        default=None,
        gt=0,
        description=("Positive provider capacity. E2B enforces it deployment-wide when sandbox ownership uses Redis; otherwise accounting is per Gateway process. Each provider defines which lifecycle states count."),
    )
    overflow_policy: SandboxOverflowPolicy = Field(
        default="wait",
        description="E2B and OpenSandbox capacity policy. OpenSandbox wait keeps its legacy soft cap; reject enforces a process-local hard cap. Burst is E2B-only.",
    )
    acquire_timeout: int = Field(
        default=30,
        gt=0,
        description="Seconds that E2B wait policy waits for capacity.",
    )
    burst_limit: int = Field(
        default=0,
        ge=0,
        description="Extra E2B capacity slots when overflow_policy is burst.",
    )
    container_prefix: str | None = Field(
        default=None,
        description="Prefix for container names",
    )
    idle_timeout: int | None = Field(
        default=None,
        ge=0,
        description="Idle timeout in seconds before released warm sandboxes/VMs are stopped (default: 600 = 10 minutes). Set to 0 to disable.",
    )

    @field_validator(
        "prewarm_max_concurrent",
        "port",
        "replicas",
        "acquire_timeout",
        "burst_limit",
        "idle_timeout",
        "health_check_skip_seconds",
        "bash_output_max_chars",
        "read_file_output_max_chars",
        "ls_output_max_chars",
        "bash_command_timeout",
        mode="before",
    )
    @classmethod
    def _reject_boolean_numeric_settings(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="a number")

    health_check_skip_seconds: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        description="BoxLite-only reclaim skip window in seconds for boxes recently released by this provider instance. Set to 0 to always validate before warm reuse.",
    )
    ownership: SandboxOwnershipConfig | None = Field(
        default=None,
        description=(
            "AioSandboxProvider/E2BSandboxProvider: where cross-instance sandbox ownership is tracked (#4206, #4341). Omitted = memory (single-instance). "
            "Multi-worker / load-balanced gateways sharing one sandbox backend must set type: redis, or peers can adopt and destroy each other's live sandboxes."
        ),
    )
    mounts: list[VolumeMountConfig] = Field(
        default_factory=list,
        description="List of volume mounts to share directories between host and container",
    )
    auto_restart: bool = Field(
        default=True,
        description="startup-only: AioSandboxProvider replaces crashed cached containers before reuse. Set false to skip liveness-based replacement.",
    )
    thread_data_mounts: bool | None = Field(
        default=None,
        description=("AioSandboxProvider: override whether /mnt/user-data is already visible through shared mounts. Omitted uses backend auto-detection; true skips explicit upload synchronization; false forces it."),
    )
    environment: dict[str, str] = Field(
        default_factory=dict,
        description="Environment variables to inject into sandbox commands (including the local provider). Values starting with $ will be resolved from host environment variables when config is loaded.",
    )
    network: SandboxNetworkConfig = Field(
        default_factory=SandboxNetworkConfig,
        description="AioSandboxProvider outbound network isolation and approval policy.",
    )

    bash_output_max_chars: int = Field(
        default=20000,
        ge=0,
        description="Maximum characters to keep from bash tool output. Output exceeding this limit is middle-truncated (head + tail), preserving the first and last half. Set to 0 to disable truncation.",
    )
    read_file_output_max_chars: int = Field(
        default=50000,
        ge=0,
        description="Maximum characters to keep from read_file tool output. Output exceeding this limit is head-truncated. Set to 0 to disable truncation.",
    )
    ls_output_max_chars: int = Field(
        default=20000,
        ge=0,
        description="Maximum characters to keep from ls tool output. Output exceeding this limit is head-truncated. Set to 0 to disable truncation.",
    )
    bash_command_timeout: float = Field(
        default=600,
        gt=0,
        allow_inf_nan=False,
        description=(
            "Provider command deadline. AIO images on the supported semver line "
            "(1.9.3+, recommended 1.11.0) enforce it server-side through "
            "`hard_timeout`; the frozen legacy `all-in-one-sandbox:latest` image "
            "only gets the bounded host-side request. `bash_command_timeout` is "
            "forwarded to each provider's command API. LocalSandbox, AioSandbox, "
            "OpenSandbox, E2B, BoxLite, Tenki, and boxd apply it to bash commands; "
            "providers without per-command timeout support retain their own "
            "defaults."
        ),
    )

    provisioner_api_key: str | None = Field(
        default=None,
        description=(
            "API key sent as X-API-Key header to the provisioner service. "
            "Must match PROVISIONER_API_KEY on the provisioner container. "
            "Both sides must be set to the same value; surrounding whitespace is "
            "stripped on each side before comparing, so a Secret-mounted key with "
            "a trailing newline still authenticates. "
            "The provisioner rejects all /api/* requests when the key is unset or mismatched."
        ),
    )
    provisioner_url: str | None = Field(
        default=None,
        description=(
            "Base URL of the sandbox provisioner (e.g. http://provisioner:8002). "
            "A non-empty value selects AioSandboxProvider's remote provisioner mode; "
            "empty, null or absent selects local Docker containers. The URL is not "
            "validated here: the documented mode detection treats any non-empty "
            "string as provisioner mode."
        ),
    )
    options: dict[str, Any] = Field(
        default_factory=dict,
        description=format_field_description(
            "sandbox.options",
            field_doc="Provider-specific startup configuration namespace for new, external, and migrated sandbox providers.",
        ),
    )

    @field_validator("options", mode="before")
    @classmethod
    def _validate_options(cls, value: object) -> dict[str, Any]:
        # Keep key rules in sync with ``deerflow.sandbox.config_validation._validate_raw_options``.
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("sandbox.options must be a mapping")
        for key in value:
            if not isinstance(key, str) or not key or key != key.strip():
                raise ValueError("sandbox.options keys must be non-empty strings without surrounding whitespace")
            valid_utf8 = True
            try:
                key.encode("utf-8")
            except UnicodeEncodeError:
                valid_utf8 = False
            if not valid_utf8:
                raise ValueError("sandbox.options keys must be valid UTF-8 strings")
        return dict(value)

    # Validation errors may be logged at startup or reload; resolved inputs can contain secrets.
    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)
