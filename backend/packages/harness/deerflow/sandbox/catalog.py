"""SDK-free sandbox provider catalog and pre-construction capability resolution.

This module is strictly SDK-free: it must never import any sandbox provider
module (``deerflow.community.*``, ``deerflow.sandbox.local.*``) or third-party
SDK at import time, during descriptor lookup, or during capability resolution.
Capability lookups run on the asyncio event loop (e.g., tool and subagent
assembly), so they must remain pure, in-memory, and zero-I/O.
"""

from __future__ import annotations

import inspect
import logging
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType, ModuleType
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from deerflow.config.sandbox_config import SandboxConfig

logger = logging.getLogger(__name__)

# Pre-construction lark-cli runtime mode for a sandbox provider:
# - "none": sandboxes do not run lark-cli.
# - "local_mount": local container AIO where the Gateway stages a managed
#   `sandbox-cli` binary directory and bind-mounts it (gateway-download mode in
#   `deerflow.integrations.lark_cli`).
# - "remote_probe": remote provisioner AIO where the provisioner advertises
#   `init-container` vs `broker` mode via capability probing.
LarkCliRuntimeMode = Literal["none", "local_mount", "remote_probe"]


@dataclass(frozen=True, slots=True)
class SandboxCapabilities:
    """Effective pre-construction capabilities resolved from sandbox config.

    Scoped strictly to Layer 1 pre-construction consumers (isolated bash
    gating, speculative prewarm, and lark-cli runtime mode). Instance-level and
    runtime capabilities (such as ``uses_thread_data_mounts``, network policy,
    and skill-isolation flags) remain on ``SandboxProvider`` / ``Sandbox``.
    """

    supports_isolated_bash: bool
    supports_prewarm: bool
    lark_cli_runtime_mode: LarkCliRuntimeMode


@dataclass(frozen=True, slots=True)
class SandboxProviderDescriptor:
    """SDK-free metadata describing a registered sandbox provider.

    ``factory``, ``validate_config``, and ``probe_readiness`` are lazy string
    references (``pkg.mod:Attr``) and are never imported when loading or
    querying the catalog.
    """

    id: str
    display_name: str
    factory: str
    resolve_capabilities: Callable[[SandboxConfig | Any], SandboxCapabilities]
    class_path_aliases: tuple[str, ...] = ()
    validate_config: str | None = None
    probe_readiness: str | None = None
    accepted_legacy_extra_keys: frozenset[str] = frozenset()
    legacy_option_mappings: Mapping[str, str] = MappingProxyType({})
    accepted_option_keys: frozenset[str] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "accepted_legacy_extra_keys", frozenset(self.accepted_legacy_extra_keys))
        object.__setattr__(self, "legacy_option_mappings", MappingProxyType(dict(self.legacy_option_mappings)))
        if self.accepted_option_keys is not None:
            object.__setattr__(self, "accepted_option_keys", frozenset(self.accepted_option_keys))

    def __hash__(self) -> int:
        return hash(
            (
                self.id,
                self.display_name,
                self.factory,
                self.resolve_capabilities,
                self.class_path_aliases,
                self.validate_config,
                self.probe_readiness,
                self.accepted_legacy_extra_keys,
                tuple(sorted(self.legacy_option_mappings.items())),
                self.accepted_option_keys,
            )
        )


_FAIL_CLOSED_CAPABILITIES = SandboxCapabilities(
    supports_isolated_bash=False,
    supports_prewarm=False,
    lark_cli_runtime_mode="none",
)
_LOCAL_CAPABILITIES = _FAIL_CLOSED_CAPABILITIES
_VEFAAS_CAPABILITIES = SandboxCapabilities(
    supports_isolated_bash=True,
    supports_prewarm=True,
    lark_cli_runtime_mode="none",
)
_ISOLATED_DEFAULT_CAPABILITIES = SandboxCapabilities(
    supports_isolated_bash=True,
    supports_prewarm=False,
    lark_cli_runtime_mode="none",
)
_AIO_LOCAL_MOUNT_CAPABILITIES = SandboxCapabilities(
    supports_isolated_bash=True,
    supports_prewarm=True,
    lark_cli_runtime_mode="local_mount",
)
_AIO_REMOTE_PROBE_CAPABILITIES = SandboxCapabilities(
    supports_isolated_bash=True,
    supports_prewarm=True,
    lark_cli_runtime_mode="remote_probe",
)


def _read_config_field(sandbox_config: Any, field_name: str) -> Any:
    if sandbox_config is None:
        return None
    if isinstance(sandbox_config, Mapping):
        return sandbox_config.get(field_name)
    return getattr(sandbox_config, field_name, None)


def _resolve_local_capabilities(_sandbox_config: Any) -> SandboxCapabilities:
    return _LOCAL_CAPABILITIES


def _resolve_aio_capabilities(sandbox_config: Any) -> SandboxCapabilities:
    provisioner_url = _read_config_field(sandbox_config, "provisioner_url")
    # Match AioSandboxProvider._load_config() / _create_backend() and the
    # documented SandboxConfig.provisioner_url contract: any non-empty string
    # selects remote provisioner mode; empty string or None selects local mode.
    if isinstance(provisioner_url, str) and provisioner_url:
        return _AIO_REMOTE_PROBE_CAPABILITIES
    return _AIO_LOCAL_MOUNT_CAPABILITIES


def _resolve_vefaas_capabilities(_sandbox_config: Any) -> SandboxCapabilities:
    return _VEFAAS_CAPABILITIES


def _resolve_isolated_default_capabilities(_sandbox_config: Any) -> SandboxCapabilities:
    return _ISOLATED_DEFAULT_CAPABILITIES


_BUILTIN_SANDBOX_DESCRIPTORS: tuple[SandboxProviderDescriptor, ...] = (
    SandboxProviderDescriptor(
        id="local",
        display_name="Local",
        factory="deerflow.sandbox.local:LocalSandboxProvider",
        class_path_aliases=("deerflow.sandbox.local.local_sandbox_provider:LocalSandboxProvider",),
        resolve_capabilities=_resolve_local_capabilities,
        accepted_legacy_extra_keys=frozenset(),
        accepted_option_keys=frozenset(),
    ),
    SandboxProviderDescriptor(
        id="aio",
        display_name="AIO",
        factory="deerflow.community.aio_sandbox:AioSandboxProvider",
        class_path_aliases=("deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider",),
        resolve_capabilities=_resolve_aio_capabilities,
        validate_config="deerflow.community.aio_sandbox.remote_backend:validate_aio_sandbox_config",
        accepted_legacy_extra_keys=frozenset(),
        accepted_option_keys=frozenset(),
    ),
    SandboxProviderDescriptor(
        id="vefaas",
        display_name="VeFaaS",
        factory="deerflow.community.vefaas_sandbox:VeFaaSSandboxProvider",
        class_path_aliases=("deerflow.community.vefaas_sandbox.provider:VeFaaSSandboxProvider",),
        resolve_capabilities=_resolve_vefaas_capabilities,
        accepted_legacy_extra_keys=frozenset(
            {
                "vefaas",
                "region",
                "endpoint",
                "function_id",
                "sandbox_base_url",
                "access_key",
                "secret_key",
                "session_token",
                "access_key_env",
                "secret_key_env",
                "session_token_env",
                "sandbox_access_token",
                "sandbox_access_header",
                "cpu_milli",
                "memory_mb",
                "timeout_minutes",
                "ready_timeout",
                "request_timeout",
                "allow_insecure_http",
                "tos_mount",
                "metadata",
                "snapshot_id",
                "pause_on_idle",
                "auto_pause",
                "snapshot_on_idle",
                "snapshot_type",
                "snapshot_retention_days",
                "snapshot_timeout",
                "max_snapshots_per_sandbox",
                "precache_images",
                "precache_on_startup",
                "command",
            }
        ),
        accepted_option_keys=frozenset(),
    ),
    SandboxProviderDescriptor(
        id="opensandbox",
        display_name="OpenSandbox",
        factory="deerflow.community.opensandbox:OpenSandboxProvider",
        class_path_aliases=("deerflow.community.opensandbox.provider:OpenSandboxProvider",),
        resolve_capabilities=_resolve_isolated_default_capabilities,
        accepted_legacy_extra_keys=frozenset(
            {
                "api_key",
                "domain",
                "protocol",
                "request_timeout",
                "use_server_proxy",
                "secure_access",
                "ready_timeout",
                "sandbox_timeout",
                "resource",
                "resource_requests",
                "thread_workspace",
            }
        ),
        accepted_option_keys=frozenset(),
    ),
    SandboxProviderDescriptor(
        id="e2b",
        display_name="E2B",
        factory="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        class_path_aliases=("deerflow.community.e2b_sandbox.e2b_sandbox_provider:E2BSandboxProvider",),
        resolve_capabilities=_resolve_isolated_default_capabilities,
        accepted_legacy_extra_keys=frozenset(
            {
                "api_key",
                "domain",
                "home_dir",
                "template",
                "mount_upload_deadline_seconds",
                "reconciliation_grace_seconds",
                "reconciliation_interval_seconds",
                "reconciliation_max_items",
                "reconciliation_max_pages",
                "reconciliation_max_seconds",
                "reconciliation_orphan_ttl_seconds",
            }
        ),
        accepted_option_keys=frozenset(),
    ),
    SandboxProviderDescriptor(
        id="boxlite",
        display_name="BoxLite",
        factory="deerflow.community.boxlite:BoxliteProvider",
        class_path_aliases=("deerflow.community.boxlite.provider:BoxliteProvider",),
        resolve_capabilities=_resolve_isolated_default_capabilities,
        accepted_legacy_extra_keys=frozenset(
            {
                "memory_mib",
                "cpus",
            }
        ),
        accepted_option_keys=frozenset(),
    ),
    SandboxProviderDescriptor(
        id="boxd",
        display_name="boxd",
        factory="deerflow.community.boxd_sandbox:BoxdSandboxProvider",
        class_path_aliases=("deerflow.community.boxd_sandbox.boxd_sandbox_provider:BoxdSandboxProvider",),
        resolve_capabilities=_resolve_isolated_default_capabilities,
        accepted_legacy_extra_keys=frozenset(
            {
                "boxd_api_key",
                "org",
                "region",
                "vcpu",
                "memory",
                "from_snapshot",
                "auto_suspend_timeout",
                "ready_timeout",
                "labels",
                "name_prefix",
            }
        ),
        accepted_option_keys=frozenset(),
    ),
    SandboxProviderDescriptor(
        id="tenki",
        display_name="Tenki",
        factory="deerflow.community.tenki:TenkiSandboxProvider",
        class_path_aliases=("deerflow.community.tenki.provider:TenkiSandboxProvider",),
        resolve_capabilities=_resolve_isolated_default_capabilities,
        accepted_legacy_extra_keys=frozenset(
            {
                "api_key",
                "base_url",
                "home_dir",
                "workspace_id",
                "cpu_cores",
                "memory_mb",
                "max_duration",
                "sticky",
                "project_id",
            }
        ),
        accepted_option_keys=frozenset(),
    ),
    SandboxProviderDescriptor(
        id="bwrap",
        display_name="Bubblewrap",
        factory="deerflow.sandbox.bwrap:BwrapSandboxProvider",
        class_path_aliases=("deerflow.sandbox.bwrap.bwrap_sandbox_provider:BwrapSandboxProvider",),
        resolve_capabilities=_resolve_isolated_default_capabilities,
        validate_config="deerflow.sandbox.bwrap.bwrap_sandbox_provider:validate_bwrap_sandbox_config",
        accepted_option_keys=frozenset({"share_network", "cgroup"}),
    ),
)


def _build_descriptor_lookup(
    descriptors: tuple[SandboxProviderDescriptor, ...] = _BUILTIN_SANDBOX_DESCRIPTORS,
) -> dict[str, SandboxProviderDescriptor]:
    lookup: dict[str, SandboxProviderDescriptor] = {}
    for descriptor in descriptors:
        keys = (descriptor.id, descriptor.factory, *descriptor.class_path_aliases)
        for key in keys:
            if key in lookup:
                raise RuntimeError(f"Duplicate sandbox catalog key: {key!r}")
            lookup[key] = descriptor
    return lookup


_DESCRIPTOR_LOOKUP: dict[str, SandboxProviderDescriptor] = _build_descriptor_lookup()
_REGISTERED_IDS_SUMMARY: str = ", ".join(descriptor.id for descriptor in _BUILTIN_SANDBOX_DESCRIPTORS)

_UNREGISTERED_PROVIDER_WARN_LOCK = threading.Lock()
_UNREGISTERED_PROVIDER_WARNED: set[str] = set()


_LOCAL_NAMESPACE = "deerflow.sandbox.local"


def is_local_namespace_module(module_path: str) -> bool:
    """Return True for the built-in local provider package or any of its submodules."""
    return module_path == _LOCAL_NAMESPACE or module_path.startswith(f"{_LOCAL_NAMESPACE}.")


def _split_valid_class_path(value: str) -> tuple[str, str] | None:
    """Validate and split a ``pkg.mod:ClassName`` reference without importing."""
    if ":" not in value:
        return None
    module_path, separator, attr_name = value.partition(":")
    if not separator or ":" in attr_name or not module_path or not attr_name:
        return None
    if not attr_name.isidentifier():
        return None
    segments = module_path.split(".")
    if any(not segment or not segment.isidentifier() for segment in segments):
        return None
    return module_path, attr_name


def _safe_module_dict(module: object) -> Mapping[str, Any] | None:
    """Return a loaded module's ``__dict__`` without triggering lazy loaders or ``__getattr__``.

    Uses ``issubclass(type(module), ModuleType)`` (avoiding ``isinstance``'s
    ``__class__`` attribute lookup on proxy objects) and
    ``ModuleType.__getattribute__`` directly so ``importlib.util.LazyLoader``
    (``_LazyModule``) stays unexecuted. Non-``ModuleType`` proxies registered in
    ``sys.modules`` are treated as unloaded.
    """
    if not issubclass(type(module), ModuleType):
        return None
    try:
        module_dict = ModuleType.__getattribute__(module, "__dict__")
    except AttributeError:
        return None
    return module_dict if isinstance(module_dict, Mapping) else None


def _read_loaded_isolation_declaration(module_path: str, attr_name: str) -> bool | None:
    """Inspect an already-loaded class or matching initialized provider without importing.

    Never calls ``importlib.import_module``, executes ``importlib.util.LazyLoader``
    modules, or triggers PEP 562 module ``__getattr__`` hooks, so capability
    resolution stays non-blocking and safe on the asyncio event loop.

    Identity rules:
    - When an initialized singleton is installed with this exact
      ``module_path:attr_name`` factory path (via ``get_sandbox_provider()`` or
      ``set_sandbox_provider(..., factory_path=...)``), its explicit boolean
      ``supports_isolated_bash`` declaration is honored directly (preserving
      identity for non-caching PEP 562 ``__getattr__`` aliases without another
      import).
    - Otherwise, when ``module_path`` is already loaded as a ``ModuleType`` in
      ``sys.modules`` and ``attr_name`` is already present in its raw ``__dict__``,
      identity is checked strictly with ``type(provider) is loaded_obj`` so
      same-named sibling classes cannot borrow each other's declarations.
    - When ``module_path`` is not loaded, is an unsupported non-``ModuleType``
      proxy, is an unexecuted ``LazyLoader`` module, or does not yet have
      ``attr_name`` in its ``__dict__`` (for example, an unmaterialized PEP 562
      lazy export or a partially initialized module):
      - An exact ``cls.__module__ == module_path`` and ``cls.__name__ == attr_name``
        match honors either explicit boolean (``True`` or ``False``).
      - A package-prefix match (``cls.__module__.startswith(f"{module_path}.")``)
        only honors ``False`` (conservative fail-closed) and never borrows
        ``True`` without verifying the exported symbol; once ``attr_name`` is
        present in ``module_path``'s ``__dict__``, the strict check above takes
        over.
    """
    # Local import avoids an import-time cycle with `sandbox_provider.py`.
    from deerflow.sandbox.sandbox_provider import SandboxProvider, get_initialized_sandbox_provider_with_factory

    provider, initialized_factory_path = get_initialized_sandbox_provider_with_factory()
    target_factory_path = f"{module_path}:{attr_name}"
    canonical_initialized_path = initialized_factory_path
    if isinstance(initialized_factory_path, str) and initialized_factory_path.strip():
        canonical_initialized_path = _strip_init_module_suffix(initialized_factory_path.strip())
    if provider is not None and canonical_initialized_path == target_factory_path:
        declared = inspect.getattr_static(provider, "supports_isolated_bash", None)
        if isinstance(declared, bool):
            return declared

    loaded_module = sys.modules.get(module_path)
    if loaded_module is not None:
        module_dict = _safe_module_dict(loaded_module)
        if module_dict is not None and attr_name in module_dict:
            loaded_obj = module_dict[attr_name]
            if isinstance(loaded_obj, type) and issubclass(loaded_obj, SandboxProvider):
                if provider is not None and type(provider) is loaded_obj:
                    declared = inspect.getattr_static(provider, "supports_isolated_bash", None)
                    if isinstance(declared, bool):
                        return declared
                declared = inspect.getattr_static(loaded_obj, "supports_isolated_bash", None)
                if isinstance(declared, bool):
                    return declared
                return None

    if provider is not None:
        cls = type(provider)
        if cls.__name__ == attr_name:
            declared = inspect.getattr_static(provider, "supports_isolated_bash", None)
            if isinstance(declared, bool):
                if cls.__module__ == module_path:
                    return declared
                if cls.__module__.startswith(f"{module_path}.") and declared is False:
                    return False

    return None


def _warn_unregistered_provider_once(use: str) -> None:
    with _UNREGISTERED_PROVIDER_WARN_LOCK:
        if use in _UNREGISTERED_PROVIDER_WARNED:
            return
        _UNREGISTERED_PROVIDER_WARNED.add(use)
    logger.warning(
        "Unregistered custom sandbox provider %r has no loaded `supports_isolated_bash` "
        "declaration and is not registered in the sandbox catalog. Allowing bash during "
        "this transitional release; unregistered providers without an explicit isolation "
        "declaration will fail closed in the next minor release.",
        use,
    )


def get_builtin_sandbox_descriptors() -> tuple[SandboxProviderDescriptor, ...]:
    """Return the immutable tuple of all built-in sandbox provider descriptors."""
    return _BUILTIN_SANDBOX_DESCRIPTORS


def _strip_init_module_suffix(normalized: str) -> str:
    """Strip a single trailing ``.__init__`` segment from a valid ``pkg.mod:Class`` path."""
    parsed = _split_valid_class_path(normalized)
    if parsed is not None:
        module_path, attr_name = parsed
        if module_path.endswith(".__init__"):
            return f"{module_path[:-9]}:{attr_name}"
    return normalized


def _lookup_descriptor(normalized: str) -> SandboxProviderDescriptor | None:
    descriptor = _DESCRIPTOR_LOOKUP.get(normalized)
    if descriptor is not None:
        return descriptor
    canonical = _strip_init_module_suffix(normalized)
    if canonical != normalized:
        return _DESCRIPTOR_LOOKUP.get(canonical)
    return None


def resolve_sandbox_descriptor(use: str) -> SandboxProviderDescriptor | None:
    """Resolve a short ID, canonical factory path, or legacy alias to its descriptor.

    Returns ``None`` for blank/non-string values, unknown short IDs, and
    unregistered custom ``pkg.mod:Class`` paths.
    """
    if not isinstance(use, str):
        return None
    normalized = use.strip()
    if not normalized:
        return None
    return _lookup_descriptor(normalized)


def resolve_sandbox_factory_path(use: str) -> str:
    """Resolve ``sandbox.use`` to a canonical ``pkg.mod:Class`` factory path.

    Registered short IDs and legacy aliases map to their descriptor's canonical
    ``factory`` path. Valid unregistered ``pkg.mod:Class`` paths pass through
    stripped with a single trailing ``.__init__`` module suffix removed: by
    design, ``pkg.__init__:Class`` is canonicalized to ``pkg:Class`` (normal
    packages define their namespace in ``__init__.py``) so both provider
    construction (``sandbox_provider.py``) and config fingerprinting treat both
    spellings identically. Blank values, malformed class paths, and unknown
    short IDs raise ``ValueError``.
    """
    if not isinstance(use, str):
        raise ValueError(f"Invalid sandbox provider {use!r}: expected a registered short ID ({_REGISTERED_IDS_SUMMARY}) or a 'module.path:ClassName' class path.")
    normalized = use.strip()
    if not normalized:
        raise ValueError(f"Sandbox provider 'sandbox.use' must not be blank. Registered providers: {_REGISTERED_IDS_SUMMARY}.")
    descriptor = _lookup_descriptor(normalized)
    if descriptor is not None:
        return descriptor.factory
    if _split_valid_class_path(normalized) is not None:
        return _strip_init_module_suffix(normalized)
    if ":" in normalized:
        raise ValueError(f"Invalid sandbox provider class path {normalized!r}. Expected 'module.path:ClassName' or a registered provider ID ({_REGISTERED_IDS_SUMMARY}).")
    raise ValueError(f"Unknown sandbox provider {normalized!r}. Registered providers: {_REGISTERED_IDS_SUMMARY}.")


def resolve_sandbox_capabilities(sandbox_config: Any) -> SandboxCapabilities:
    """Resolve effective pre-construction capabilities from ``sandbox_config``.

    - Registered providers delegate to their descriptor's pure resolver.
    - Blank values, unknown short IDs, and malformed paths fail closed.
    - Unregistered custom ``pkg.mod:Class`` providers honor an explicit boolean
      ``supports_isolated_bash`` declaration when already loaded/initialized,
      and otherwise emit a once-per-``use`` transitional warning while keeping
      ``supports_isolated_bash=True`` (with prewarm and lark-cli disabled).
    """
    use = _read_config_field(sandbox_config, "use")
    if not isinstance(use, str):
        return _FAIL_CLOSED_CAPABILITIES
    normalized = use.strip()
    if not normalized:
        return _FAIL_CLOSED_CAPABILITIES

    descriptor = _lookup_descriptor(normalized)
    if descriptor is not None:
        return descriptor.resolve_capabilities(sandbox_config)

    canonical = _strip_init_module_suffix(normalized)
    parsed = _split_valid_class_path(canonical)
    if parsed is None:
        return _FAIL_CLOSED_CAPABILITIES

    module_path, attr_name = parsed
    if is_local_namespace_module(module_path):
        # Any spelling inside the built-in local package (e.g. the importable
        # ``deerflow.sandbox.local.__init__``) constructs a host-local provider,
        # so it fails closed even before its module is loaded.
        return _LOCAL_CAPABILITIES
    declared = _read_loaded_isolation_declaration(module_path, attr_name)
    if declared is not None:
        return _ISOLATED_DEFAULT_CAPABILITIES if declared else _FAIL_CLOSED_CAPABILITIES

    _warn_unregistered_provider_once(canonical)
    return _ISOLATED_DEFAULT_CAPABILITIES


__all__ = [
    "LarkCliRuntimeMode",
    "SandboxCapabilities",
    "SandboxProviderDescriptor",
    "get_builtin_sandbox_descriptors",
    "resolve_sandbox_capabilities",
    "resolve_sandbox_descriptor",
    "resolve_sandbox_factory_path",
]
