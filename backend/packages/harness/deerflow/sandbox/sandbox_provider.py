import asyncio
import logging
import os
import signal
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING, Any

from deerflow.config import get_app_config
from deerflow.reflection import resolve_class
from deerflow.sandbox.catalog import SandboxProviderDescriptor, resolve_sandbox_factory_path
from deerflow.sandbox.config_validation import (
    EffectiveSandboxBindingSpec,
    SandboxConfigValidationError,
    _canonicalize_cluster_nodes,
    _dump_basemodel_preserving_secrets,
    _extract_object_attrs,
    _freeze_option_value,
    _is_mock_object,
    _normalize_redis_url_for_comparison,
    _thaw_frozen_value,
    resolve_and_validate_sandbox_config,
)
from deerflow.sandbox.exceptions import SandboxRuntimeError
from deerflow.sandbox.lease import run_sync_lifecycle_operation
from deerflow.sandbox.recovery import SandboxFailureEvidence, SandboxInstanceRef
from deerflow.sandbox.sandbox import Sandbox

if TYPE_CHECKING:
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.skills.projection import SkillProjectionPaths

logger = logging.getLogger(__name__)


class SandboxConfigBindingError(SandboxConfigValidationError):
    """Raised when a host or client attempts to bind an incompatible sandbox configuration."""


class SandboxProvider(ABC):
    """Abstract base class for sandbox providers"""

    uses_thread_data_mounts: bool = False
    supports_instance_recovery: bool = False
    needs_upload_permission_adjustment: bool = True
    # Optional isolation declaration for unregistered external providers during
    # transition. Registered providers use their catalog descriptor instead.
    supports_isolated_bash: bool | None = None
    # Capability for enforcing a lead Agent's physical skill view across the
    # provider's current Agent-accessible tool surface. Host-backed providers
    # must return False whenever shell access can bypass managed path mappings.
    supports_agent_skill_isolation: bool = False
    # Opt in only when acquire/reuse itself exposes the prepared thread view,
    # without a separate sync_agent_skills upload before tools can access it.
    supports_lazy_agent_skill_isolation: bool = False
    # Opt in only with can_preserve_skill_view: durable batch items may then
    # pin a thread view to share the sandbox of the lead that submitted them.
    supports_skill_view_pinning: bool = False

    _signal_handlers_deferred = False

    def require_isolated_skill_scope(self) -> None:
        """Require isolation and a live workspace shared with the thread sandbox."""
        provider_name = type(self).__name__
        if not self.supports_agent_skill_isolation:
            raise SandboxRuntimeError(f"Sandbox provider {provider_name} cannot enforce subagent skill filesystem isolation")
        if not self.uses_thread_data_mounts:
            raise SandboxRuntimeError(
                f"Sandbox provider {provider_name} cannot share the thread workspace with a separate subagent skill view. "
                "For a task with a live lead using the default shared skill catalog, configure an explicit matching skills list on the lead to reuse its sandbox. "
                "For request-scoped skill storage or separate skill views, use a provider with shared thread storage."
            )

    def can_preserve_skill_view(self, thread_id: str, *, user_id: str, view_signature: str) -> bool:
        """Whether this scope's sandbox shows that thread view revision.

        Asked under the thread's projection lock, only when
        ``supports_skill_view_pinning`` is set, before a durable batch item
        pins the host view (``view_signature`` from its manifest) to share the
        lead's sandbox. True vouches that the view the provider installed in
        the sandbox is that revision, and that it installs nothing else while
        the host view stays pinned. Code running in the sandbox with write
        access to the view can still change it, as it can for the lead. The
        default keeps such items on their own skill view; providers with live
        thread mounts can give them one. This lookup reads only in-memory
        state.
        """
        return False

    def requires_eager_agent_skill_sync(self, thread_id: str, *, user_id: str | None) -> bool:
        """Whether this scope needs eager synchronization on a lazy provider.

        Providers can require eager acquisition and strict ``sync_agent_skills``
        when an active or initializing remote could reuse an older skill view.
        This lookup reads only in-memory state.
        """
        return False

    def _register_signal_handlers(self) -> None:
        """Install process signal handlers for providers that own sandbox resources."""

    def _register_or_defer_signal_handlers(self) -> None:
        if threading.current_thread() is threading.main_thread():
            self._register_signal_handlers()
        else:
            self._signal_handlers_deferred = True

    @contextmanager
    def gateway_signal_handlers(self) -> Iterator[None]:
        """Install a worker-built provider's SIGHUP fallback for the Gateway lifespan."""
        if not self._signal_handlers_deferred or not hasattr(signal, "SIGHUP") or threading.current_thread() is not threading.main_thread():
            yield
            return

        previous = signal.getsignal(signal.SIGHUP)
        if previous is None:  # A native handler cannot be restored with signal.signal().
            yield
            return
        self._register_signal_handlers()
        installed = signal.getsignal(signal.SIGHUP)
        self._signal_handlers_deferred = False
        try:
            yield
        finally:
            if signal.getsignal(signal.SIGHUP) is installed:
                signal.signal(signal.SIGHUP, previous)
            self._signal_handlers_deferred = True

    @abstractmethod
    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        """Acquire a sandbox environment and return its ID.

        Returns:
            The ID of the acquired sandbox environment.
        """
        pass

    async def acquire_async(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        """Acquire a sandbox without blocking the event loop.

        Most sandbox providers expose a synchronous lifecycle API because local
        Docker/provisioner operations are blocking. Async runtimes should call
        this method so those blocking operations run in a worker thread instead
        of stalling the event loop.
        """
        return await asyncio.to_thread(self.acquire, thread_id, user_id=user_id)

    def acquire_instance(self, thread_id: str | None = None, *, user_id: str | None = None) -> SandboxInstanceRef:
        """Acquire a concrete generation, keeping the returned client and its ID together."""
        raise NotImplementedError(f"{type(self).__name__} does not implement instance recovery")

    async def acquire_instance_async(self, thread_id: str | None = None, *, user_id: str | None = None) -> SandboxInstanceRef:
        """Acquire a concrete generation without blocking the event loop."""
        raise NotImplementedError(f"{type(self).__name__} does not implement instance recovery")

    def report_failure(self, ref: SandboxInstanceRef, evidence: SandboxFailureEvidence) -> None:
        """Record evidence against this exact client via an in-memory update."""
        raise NotImplementedError(f"{type(self).__name__} does not implement instance recovery")

    def release_instance(self, ref: SandboxInstanceRef) -> None:
        """Return this generation only. A late release cannot park a replacement."""
        raise NotImplementedError(f"{type(self).__name__} does not implement instance recovery")

    def sync_agent_skills(
        self,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
        projection: "SkillProjectionPaths",
    ) -> None:
        """Synchronize a prepared thread skill projection into a sandbox.

        Bind-mount providers observe the stable projection roots directly and
        use this no-op implementation. Upload-based providers override it.
        """

    async def sync_agent_skills_async(
        self,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
        projection: "SkillProjectionPaths",
    ) -> None:
        """Async wrapper that keeps lifecycle ownership until sync finishes."""
        await run_sync_lifecycle_operation(
            self.sync_agent_skills,
            sandbox_id,
            thread_id=thread_id,
            user_id=user_id,
            projection=projection,
        )

    @abstractmethod
    def get(self, sandbox_id: str) -> Sandbox | None:
        """Get a sandbox environment by ID.

        Args:
            sandbox_id: The ID of the sandbox environment to retain.
        """
        pass

    def get_scoped(
        self,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
    ) -> Sandbox | None:
        """Return an active sandbox only when it belongs to this identity.

        This hook must remain a non-blocking in-memory lookup. Providers that
        do not implement identity-aware lookup fail closed; the caller then
        resolves the canonical sandbox through ``acquire``.
        """
        del sandbox_id, thread_id, user_id
        return None

    def delete_thread_upload(self, thread_id: str, filename: str, *, user_id: str | None) -> None:
        """Remove the remote copy of an upload the Gateway has just deleted.

        Providers that mount the Gateway's thread directory, or keep no copy
        outside the Gateway, need nothing here.
        """
        del thread_id, filename, user_id

    def delete_thread_storage(self, thread_id: str, *, user_id: str | None) -> None:
        """Remove thread files the provider keeps outside the Gateway.

        Called before a thread is deleted. Raise when the files could not be
        removed so the deletion can be retried.
        """
        del thread_id, user_id

    @contextmanager
    def prepare_thread_storage_deletion(self, thread_id: str, *, user_id: str | None) -> Iterator[Callable[[], None]]:
        """Reserve cleanup resources without deleting files. Release even if the purge is skipped.

        Providers that need capacity should acquire it before yielding. The
        Gateway calls the yielded purge only after worker shutdown.
        """
        yield partial(self.delete_thread_storage, thread_id, user_id=user_id)

    @abstractmethod
    def release(self, sandbox_id: str) -> None:
        """Release a sandbox environment.

        Args:
            sandbox_id: The ID of the sandbox environment to destroy.
        """
        pass

    def reset(self) -> None:
        """Clear cached state that survives provider instance replacement.

        Provider overrides can release resources and make the instance unusable.
        """
        pass

    def sandbox_network_mode(self) -> str:
        """Return the provider's effective outbound network mode."""
        return "open"

    def sandbox_network_temporary_grant_ttl(self) -> int:
        return 300

    def consume_network_policy_events(self, sandbox_id: str) -> list[dict[str, object]]:
        """Claim the oldest unsurfaced trusted-proxy event for a sandbox.

        Providers without a managed network policy use the empty default.
        """
        del sandbox_id
        return []

    async def consume_network_policy_events_async(self, sandbox_id: str) -> list[dict[str, object]]:
        return await run_sync_lifecycle_operation(
            self.consume_network_policy_events,
            sandbox_id,
        )

    def deny_pending_network_policy_events(self, sandbox_id: str) -> bool:
        """Atomically deny all unsurfaced trusted-proxy events for a sandbox."""
        del sandbox_id
        return False

    async def deny_pending_network_policy_events_async(self, sandbox_id: str) -> bool:
        return await run_sync_lifecycle_operation(
            self.deny_pending_network_policy_events,
            sandbox_id,
        )

    def decide_network_policy_request(self, sandbox_id: str, request_id: str, decision: str) -> bool:
        """Apply a user decision to one trusted-proxy event."""
        del sandbox_id, request_id, decision
        return False

    async def decide_network_policy_request_async(self, sandbox_id: str, request_id: str, decision: str) -> bool:
        return await run_sync_lifecycle_operation(
            self.decide_network_policy_request,
            sandbox_id,
            request_id,
            decision,
        )


class _BindingToken:
    """Per-binding lifecycle token tracking rollback, adoption, and bound config snapshots."""

    __slots__ = (
        "rolled_back",
        "pending_adopters",
        "confirmed_adopters",
        "creator_rolled_back",
        "provider_borrowed",
        "app_config_snapshot",
        "sandbox_config_snapshot",
        "validated_sandbox_config",
        "aio_enforced_shell_sessions",
        "effective_ownership",
        "skills_container_path",
    )

    def __init__(
        self,
        *,
        app_config_snapshot: Any | None = None,
        sandbox_config_snapshot: Any | None = None,
        validated_sandbox_config: Any | None = None,
        aio_enforced_shell_sessions: int | None = None,
        effective_ownership: tuple[Any, ...] | None = None,
        skills_container_path: str | None = None,
    ) -> None:
        self.rolled_back = False
        self.pending_adopters = 0
        self.confirmed_adopters = 0
        self.creator_rolled_back = False
        self.provider_borrowed = False
        self.app_config_snapshot = app_config_snapshot
        self.sandbox_config_snapshot = sandbox_config_snapshot
        self.validated_sandbox_config = validated_sandbox_config
        self.aio_enforced_shell_sessions = aio_enforced_shell_sessions
        self.effective_ownership = effective_ownership
        self.skills_container_path = skills_container_path


_default_sandbox_provider: SandboxProvider | None = None
_default_sandbox_factory_path: str | None = None
_default_sandbox_provider_binding: EffectiveSandboxBindingSpec | None = None
_active_sandbox_binding: EffectiveSandboxBindingSpec | None = None
_active_binding_token: _BindingToken | None = None
_cold_start_validated_binding: ContextVar[tuple[EffectiveSandboxBindingSpec, object | None] | None] = ContextVar("_cold_start_validated_binding", default=None)
_lifecycle_generation: int = 0
_state_generation: int = 0
# Guards every read and write of
# `(_default_sandbox_provider, _default_sandbox_factory_path, _default_sandbox_provider_binding, _active_sandbox_binding, _active_binding_token, _lifecycle_generation, _state_generation)`
# as a single atomic tuple. The singleton is
# reachable from more than one OS thread (e.g. the main event loop and the Feishu
# channel thread, which runs its own loop), so a bare check-then-create can double
# initialize the provider, and an unsynchronized reset/shutdown racing a get can
# hand a caller `None` or a torn instance. Every access to the globals above takes
# this lock, including the read+return in `get_sandbox_provider()`.
#
# The lock guards only the reference swap. Config validation hooks, provider
# callbacks (`__init__`, `reset()`, `shutdown()`), and the dynamic import in
# `resolve_class()` run *outside* the lock: they may invoke catalog helpers that
# take `_provider_lock` or execute plugin-supplied code (`config.sandbox.use`
# resolves to an arbitrary class) that may be slow or re-enter these lifecycle
# functions. Holding a non-reentrant `threading.Lock` across them would
# self-deadlock and block every concurrent `get()` during slow teardown.
_provider_lock = threading.Lock()

# Number of hosts (the Gateway lifespan) currently owning provider shutdown.
# Providers built while it is positive leave SIGTERM/SIGINT to the host, which
# drains in-flight runs before calling `shutdown_sandbox_provider()`. Guarded by
# `_provider_lock`; read by provider constructors, never under it.
_host_shutdown_owners = 0


@contextmanager
def hold_sandbox_shutdown_ownership() -> Iterator[None]:
    """Declare that the host, not provider signal handlers, shuts sandboxes down.

    Enter this before any provider can be built. Providers built inside it skip
    their SIGTERM/SIGINT handlers and keep the SIGHUP fallback, since uvicorn
    does not handle SIGHUP. A provider built earlier keeps the handlers it
    already installed.
    """
    global _host_shutdown_owners
    with _provider_lock:
        _host_shutdown_owners += 1
    try:
        yield
    finally:
        with _provider_lock:
            _host_shutdown_owners -= 1


def host_owns_sandbox_shutdown() -> bool:
    """Return whether a host currently owns sandbox provider shutdown."""
    with _provider_lock:
        return _host_shutdown_owners > 0


def get_initialized_sandbox_provider() -> SandboxProvider | None:
    """Return the provider only when another lifecycle path initialized it."""
    with _provider_lock:
        return _default_sandbox_provider


def get_initialized_sandbox_provider_with_factory() -> tuple[SandboxProvider | None, str | None]:
    """Return the initialized provider together with the factory path that constructed it."""
    with _provider_lock:
        return _default_sandbox_provider, _default_sandbox_factory_path


def _build_binding_conflict_error(
    active: EffectiveSandboxBindingSpec,
    candidate: EffectiveSandboxBindingSpec,
) -> SandboxConfigBindingError:
    active_provider = active.provider_id or "custom"
    candidate_provider = candidate.provider_id or "custom"
    if active.factory_path == candidate.factory_path and active_provider == candidate_provider:
        detail = f"provider '{active_provider}' ({active.factory_path}) is already bound with a different effective configuration."
    else:
        detail = f"active binding is provider '{active_provider}' ({active.factory_path}), cannot bind incompatible provider '{candidate_provider}' ({candidate.factory_path})."
    return SandboxConfigBindingError(f"Sandbox configuration conflict: {detail} Only one sandbox configuration may be bound per process; restart the process to switch sandbox providers (or call reset_sandbox_provider() in tests).")


def extract_bindable_sandbox_config(app_config: Any) -> Any | None:
    """Extract a bindable sandbox config from *app_config*, or ``None`` for lightweight test stubs.

    Real ``AppConfig`` instances always return ``app_config.sandbox`` (fail-closed
    in production). Non-``AppConfig`` test doubles return ``sandbox`` only when it
    is a real ``SandboxConfig``, a mapping with a string ``use``, or a non-mock
    object with a string ``use`` attribute.
    """
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig

    if isinstance(app_config, AppConfig) and not _is_mock_object(app_config):
        return app_config.sandbox
    sandbox = getattr(app_config, "sandbox", None)
    if isinstance(sandbox, SandboxConfig) and not _is_mock_object(sandbox):
        return sandbox
    if isinstance(sandbox, Mapping) and isinstance(sandbox.get("use"), str):
        return sandbox
    if sandbox is not None and not isinstance(sandbox, type) and not _is_mock_object(sandbox) and isinstance(getattr(sandbox, "use", None), str):
        return sandbox
    return None


def get_active_sandbox_binding() -> EffectiveSandboxBindingSpec | None:
    """Return the active process-wide sandbox binding spec, or ``None`` if unbound.

    Pure locked in-memory read (zero I/O, safe on the asyncio event loop).
    """
    with _provider_lock:
        return _active_sandbox_binding


def _sandbox_config_already_validated_for(provider_id: str, sandbox_config: object) -> bool:
    """Return whether unified validation already audited *provider_id*'s config.

    Providers warn on unknown top-level keys themselves so standalone
    construction and unit tests still report them. An active binding suppresses
    the provider's own warning only for the exact validated startup ``sandbox``
    config or its construction snapshot, so a different config for the same
    provider still reports its unknown keys. The pending cold-start path only
    suppresses the warning for the exact ``sandbox`` config instance that was
    validated, so a hot reload during provider construction still warns about
    newly introduced unknown keys.
    """
    if sandbox_config is None:
        return False
    with _provider_lock:
        binding = _active_sandbox_binding
        binding_token = _active_binding_token
    if binding is not None and binding_token is not None and binding.provider_id == provider_id and (sandbox_config is binding_token.validated_sandbox_config or sandbox_config is binding_token.sandbox_config_snapshot):
        return True
    pending = _cold_start_validated_binding.get()
    if pending is None:
        return False
    pending_spec, validated_sandbox_config = pending
    return pending_spec.provider_id == provider_id and validated_sandbox_config is sandbox_config


_AIO_SHELL_SESSION_HEADROOM = 1
_OWNERSHIP_PINNING_PROVIDERS = frozenset({"aio", "e2b", "vefaas"})
_SKILLS_PATH_PINNING_PROVIDERS = frozenset({"aio", "local", "e2b", "boxd", "opensandbox", "vefaas"})
_ENV_OWNERSHIP_REDIS_URL = "DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL"
_ENV_STREAM_BRIDGE_REDIS_URL = "DEER_FLOW_STREAM_BRIDGE_REDIS_URL"


def _extract_sandbox_environment_mapping(sandbox_config: Any) -> Mapping[str, Any]:
    if isinstance(sandbox_config, Mapping):
        env = sandbox_config.get("environment")
    else:
        env = getattr(sandbox_config, "environment", None)
    return env if isinstance(env, Mapping) else {}


def _extract_max_running_subagents(app_config: Any | None) -> int | None:
    if app_config is None or _is_mock_object(app_config):
        return None
    subagent_runtime = getattr(app_config, "subagent_runtime", None)
    if subagent_runtime is None or _is_mock_object(subagent_runtime):
        return None
    max_running = getattr(subagent_runtime, "max_running", None)
    if isinstance(max_running, int) and not isinstance(max_running, bool):
        return max_running
    return None


def _extract_normalized_skills_container_path(app_config: Any | None) -> str | None:
    if app_config is None or _is_mock_object(app_config):
        return None
    skills = getattr(app_config, "skills", None)
    if skills is None or _is_mock_object(skills):
        return None
    raw_path = getattr(skills, "container_path", None)
    if not isinstance(raw_path, str) or not raw_path:
        return None
    return raw_path.rstrip("/") or None


def _resolve_effective_ownership(
    sandbox_config: Any,
    app_config: Any | None,
    *,
    require_context: bool = False,
) -> tuple[Any, tuple[Any, ...]] | None:
    """Resolve ownership once, returning ``(pinned_ownership_config, comparable_key)``.

    Both the comparison key and the private lazy-construction snapshot use this
    same resolved ``SandboxOwnershipConfig`` (with concrete ``redis_url`` filled
    in when resolved; cluster mode with no configured seed URL leaves
    ``redis_url=None``), so later environment-variable mutations cannot make
    lazy provider construction diverge from the active binding.
    """
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxOwnershipConfig
    from deerflow.config.stream_bridge_config import StreamBridgeConfig
    from deerflow.sandbox.ownership.factory import resolve_ownership_config

    ownership_raw = sandbox_config.get("ownership") if isinstance(sandbox_config, Mapping) else getattr(sandbox_config, "ownership", None)
    if sandbox_config is None and isinstance(app_config, AppConfig) and not _is_mock_object(app_config):
        ownership_raw = getattr(app_config.sandbox, "ownership", None)

    has_app_context = isinstance(app_config, AppConfig) and not _is_mock_object(app_config)
    if require_context and not has_app_context and ownership_raw is None:
        return None

    ownership_cfg: SandboxOwnershipConfig | None = None
    if isinstance(ownership_raw, SandboxOwnershipConfig) and not _is_mock_object(ownership_raw):
        ownership_cfg = ownership_raw
    elif isinstance(ownership_raw, Mapping):
        try:
            ownership_cfg = SandboxOwnershipConfig.model_validate(dict(ownership_raw))
        except Exception as exc:
            raise SandboxConfigValidationError("sandbox.ownership configuration is invalid.") from exc

    stream_bridge_cfg: StreamBridgeConfig | None = None
    if has_app_context:
        raw_bridge = getattr(app_config, "stream_bridge", None)
        if isinstance(raw_bridge, StreamBridgeConfig) and not _is_mock_object(raw_bridge):
            stream_bridge_cfg = raw_bridge
        elif isinstance(raw_bridge, Mapping):
            try:
                stream_bridge_cfg = StreamBridgeConfig.model_validate(dict(raw_bridge))
            except Exception as exc:
                raise SandboxConfigValidationError("stream_bridge configuration is invalid.") from exc

    resolved = resolve_ownership_config(ownership_cfg, stream_bridge=stream_bridge_cfg)
    effective_redis_url: str | None = None
    pinned_ownership = resolved
    if resolved.type == "redis":
        raw_url = resolved.redis_url or os.getenv(_ENV_OWNERSHIP_REDIS_URL) or os.getenv(_ENV_STREAM_BRIDGE_REDIS_URL) or os.getenv("REDIS_URL") or (None if resolved.redis_mode == "cluster" else "redis://localhost:6379/0")
        pinned_ownership = resolved.model_copy(update={"redis_url": raw_url})
        effective_redis_url = _normalize_redis_url_for_comparison(raw_url)

    key = (
        resolved.type,
        effective_redis_url,
        resolved.redis_mode,
        tuple(_canonicalize_cluster_nodes(resolved.redis_cluster_nodes)),
        resolved.renewal_interval_seconds,
        resolved.ttl_multiplier,
        resolved.key_prefix,
    )
    return pinned_ownership, key


def _extract_effective_ownership_key(
    sandbox_config: Any,
    app_config: Any | None,
    *,
    require_context: bool = False,
) -> tuple[Any, ...] | None:
    """Compute a comparable key for effective ownership (including stream_bridge inference)."""
    resolved_pair = _resolve_effective_ownership(sandbox_config, app_config, require_context=require_context)
    return resolved_pair[1] if resolved_pair is not None else None


def _parse_aio_max_shell_sessions(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise SandboxConfigValidationError("sandbox.environment.MAX_SHELL_SESSIONS must be a positive integer") from exc
    if value <= 0:
        raise SandboxConfigValidationError("sandbox.environment.MAX_SHELL_SESSIONS must be a positive integer")
    return value


def _compute_aio_enforced_shell_sessions(
    sandbox_config: Any,
    app_config: Any | None,
) -> int | None:
    """Compute the minimum shell-session capacity enforced by an AIO backend at discovery/reuse."""
    if app_config is None and sandbox_config is None:
        return None
    pinned_max_running = _extract_max_running_subagents(app_config)
    if pinned_max_running is None:
        pinned_max_running = 3
    enforced = pinned_max_running + _AIO_SHELL_SESSION_HEADROOM
    env = _extract_sandbox_environment_mapping(sandbox_config)
    raw_limit = env.get("MAX_SHELL_SESSIONS")
    if raw_limit is not None:
        enforced = max(enforced, _parse_aio_max_shell_sessions(raw_limit))
    return enforced


def _make_binding_token(
    candidate: EffectiveSandboxBindingSpec,
    *,
    app_config_snapshot: Any | None,
    sandbox_config_snapshot: Any | None,
    validated_sandbox_config: Any | None = None,
) -> _BindingToken:
    """Build a ``_BindingToken`` with precomputed compatibility metadata outside ``_provider_lock``."""
    aio_enforced: int | None = None
    effective_ownership: tuple[Any, ...] | None = None
    skills_path: str | None = None
    if app_config_snapshot is not None or sandbox_config_snapshot is not None:
        effective_sandbox = sandbox_config_snapshot or getattr(app_config_snapshot, "sandbox", None)
        if candidate.provider_id == "aio":
            aio_enforced = _compute_aio_enforced_shell_sessions(effective_sandbox, app_config_snapshot)
        if candidate.provider_id in _OWNERSHIP_PINNING_PROVIDERS:
            resolved_pair = _resolve_effective_ownership(effective_sandbox, app_config_snapshot)
            if resolved_pair is not None:
                pinned_ownership, effective_ownership = resolved_pair
                if sandbox_config_snapshot is not None:
                    sandbox_config_snapshot = sandbox_config_snapshot.model_copy(update={"ownership": pinned_ownership})
                if app_config_snapshot is not None:
                    updated_sandbox = sandbox_config_snapshot or app_config_snapshot.sandbox.model_copy(update={"ownership": pinned_ownership})
                    app_config_snapshot = app_config_snapshot.model_copy(update={"sandbox": updated_sandbox})
        if candidate.provider_id in _SKILLS_PATH_PINNING_PROVIDERS:
            skills_path = _extract_normalized_skills_container_path(app_config_snapshot)
    return _BindingToken(
        app_config_snapshot=app_config_snapshot,
        sandbox_config_snapshot=sandbox_config_snapshot,
        validated_sandbox_config=validated_sandbox_config,
        aio_enforced_shell_sessions=aio_enforced,
        effective_ownership=effective_ownership,
        skills_container_path=skills_path,
    )


def _validate_aio_shell_capacity(
    candidate: EffectiveSandboxBindingSpec,
    *,
    incoming_max_running: int | None,
    incoming_env: Mapping[str, Any],
    pinned_token: _BindingToken | None = None,
) -> None:
    """Validate incoming ``subagent_runtime.max_running`` against AIO's enforced shell capacity."""
    if candidate.provider_id != "aio":
        return

    if pinned_token is None:
        raw_limit = incoming_env.get("MAX_SHELL_SESSIONS")
        if raw_limit is None:
            return
        max_shell_sessions = _parse_aio_max_shell_sessions(raw_limit)
        if incoming_max_running is not None:
            required = incoming_max_running + _AIO_SHELL_SESSION_HEADROOM
            if max_shell_sessions < required:
                raise SandboxConfigValidationError(f"sandbox.environment.MAX_SHELL_SESSIONS must be at least subagent_runtime.max_running + {_AIO_SHELL_SESSION_HEADROOM} ({required} for the current configuration)")
        return

    if incoming_max_running is None or pinned_token.aio_enforced_shell_sessions is None:
        return
    required = incoming_max_running + _AIO_SHELL_SESSION_HEADROOM
    pinned_enforced = pinned_token.aio_enforced_shell_sessions
    if required > pinned_enforced:
        raise SandboxConfigBindingError(
            f"Sandbox configuration conflict: subagent_runtime.max_running={incoming_max_running} requires "
            f"{required} AIO shell sessions (max_running + {_AIO_SHELL_SESSION_HEADROOM}), which exceeds the "
            f"pinned AIO provider enforced shell budget ({pinned_enforced}). Restart the process to change AIO shell capacity."
        )


def _validate_binding_reuse_compatibility(
    candidate: EffectiveSandboxBindingSpec,
    *,
    incoming_max_running: int | None,
    incoming_env: Mapping[str, Any],
    incoming_ownership: tuple[Any, ...] | None,
    incoming_skills_path: str | None,
    pinned_token: _BindingToken | None,
) -> None:
    """Pure locked comparison of non-sandbox startup settings pinned by the active binding."""
    if pinned_token is None:
        return
    _validate_aio_shell_capacity(
        candidate,
        incoming_max_running=incoming_max_running,
        incoming_env=incoming_env,
        pinned_token=pinned_token,
    )
    if candidate.provider_id in _OWNERSHIP_PINNING_PROVIDERS and incoming_ownership is not None and pinned_token.effective_ownership is not None and incoming_ownership != pinned_token.effective_ownership:
        pinned_type = pinned_token.effective_ownership[0]
        incoming_type = incoming_ownership[0]
        detail = f"both resolve to type={pinned_type!r} with different endpoint or lease settings" if pinned_type == incoming_type else f"active type={pinned_type!r}, incoming type={incoming_type!r}"
        raise SandboxConfigBindingError(
            f"Sandbox configuration conflict: effective sandbox ownership for provider '{candidate.provider_id}' "
            f"differs from the active binding ({detail}). "
            "Restart the process or call reset_sandbox_provider() before changing sandbox ownership or stream_bridge settings."
        )
    if candidate.provider_id in _SKILLS_PATH_PINNING_PROVIDERS and incoming_skills_path is not None and pinned_token.skills_container_path is not None and incoming_skills_path != pinned_token.skills_container_path:
        raise SandboxConfigBindingError(
            f"Sandbox configuration conflict: skills.container_path={incoming_skills_path!r} differs from the "
            f"active binding's pinned skills root ({pinned_token.skills_container_path!r}) for provider "
            f"'{candidate.provider_id}'. Restart the process or call reset_sandbox_provider() before changing skills.container_path."
        )


def _clone_sandbox_snapshot_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Clone declared common fields via validated Python values and extras/options via option freezing."""
    from deerflow.config.sandbox_config import SandboxConfig

    declared_common_fields = set(SandboxConfig.model_fields) - {"options"}
    common_input = {key: value for key, value in fields.items() if key in declared_common_fields}
    validated_common = SandboxConfig.model_validate(common_input)
    cloned = validated_common.model_dump(mode="python", include=set(common_input))
    for key, value in fields.items():
        if key not in declared_common_fields:
            cloned[key] = _thaw_frozen_value(_freeze_option_value(value, field_path=f"sandbox.{key}"))
    return cloned


def _snapshot_bound_configs(
    sandbox_config: Any,
    app_config: Any | None = None,
) -> tuple[Any | None, Any | None]:
    """Capture isolated startup snapshots for lazy provider construction.

    Returns ``(app_config_snapshot, sandbox_config_snapshot)``. Handles
    ``SandboxConfig`` instances, mappings, and accepted namespace objects using
    the same field extraction as validation; rejects inputs that cannot be
    normalized into a ``SandboxConfig`` snapshot before installing a binding.
    When only *sandbox_config* is supplied (e.g., direct ``bind_sandbox_config()``),
    captures non-sandbox fields (such as ``skills.container_path`` and
    ``subagent_runtime``) from the loaded config or a non-committing read of
    ``config.yaml`` (via ``defer_app_config_commit()``) without publishing
    ``_app_config`` or applying singletons, then overlays *sandbox_config*.
    Lightweight test stubs passed as *app_config* return ``(None, None)`` so
    synthetic test fixtures keep their existing ``get_app_config()`` behavior.
    """
    from pydantic import BaseModel

    from deerflow.config.app_config import (
        AppConfig,
        defer_app_config_commit,
        peek_loaded_app_config,
    )
    from deerflow.config.app_config import get_app_config as load_app_config
    from deerflow.config.sandbox_config import SandboxConfig

    if app_config is not None and not (isinstance(app_config, AppConfig) and not _is_mock_object(app_config)):
        return None, None

    sandbox_snapshot: SandboxConfig | None = None
    if isinstance(sandbox_config, SandboxConfig) and not _is_mock_object(sandbox_config):
        sandbox_snapshot = sandbox_config.model_copy(deep=True)
    elif isinstance(sandbox_config, BaseModel) and not _is_mock_object(sandbox_config):
        try:
            dumped = _dump_basemodel_preserving_secrets(sandbox_config, field_path="sandbox")
            sandbox_snapshot = SandboxConfig.model_validate(dumped)
        except Exception as exc:
            raise SandboxConfigValidationError("Sandbox configuration model could not be normalized into a construction snapshot.") from exc
    elif isinstance(sandbox_config, Mapping):
        try:
            sandbox_snapshot = SandboxConfig.model_validate(_clone_sandbox_snapshot_fields(sandbox_config))
        except Exception as exc:
            raise SandboxConfigValidationError("Sandbox configuration mapping could not be normalized into a construction snapshot.") from exc
    elif sandbox_config is not None and not isinstance(sandbox_config, type) and not _is_mock_object(sandbox_config):
        extracted = _extract_object_attrs(sandbox_config, declared_fields=set(SandboxConfig.model_fields))
        if isinstance(extracted.get("use"), str):
            try:
                sandbox_snapshot = SandboxConfig.model_validate(_clone_sandbox_snapshot_fields(extracted))
            except Exception as exc:
                raise SandboxConfigValidationError("Sandbox configuration object could not be normalized into a construction snapshot.") from exc

    app_snapshot: AppConfig | None = None
    if app_config is not None:
        try:
            app_snapshot = app_config.model_copy(deep=True)
        except Exception:
            app_snapshot = app_config.model_copy()
        if sandbox_snapshot is not None:
            app_snapshot = app_snapshot.model_copy(update={"sandbox": sandbox_snapshot})
    elif sandbox_snapshot is not None:
        base = peek_loaded_app_config(use_runtime_override=False)
        if base is None:
            try:
                with defer_app_config_commit():
                    base = load_app_config(use_runtime_override=False)
            except FileNotFoundError:
                base = None
        if isinstance(base, AppConfig) and not _is_mock_object(base):
            try:
                app_snapshot = base.model_copy(deep=True).model_copy(update={"sandbox": sandbox_snapshot})
            except Exception:
                app_snapshot = base.model_copy(update={"sandbox": sandbox_snapshot})
        else:
            app_snapshot = AppConfig(sandbox=sandbox_snapshot)

    return app_snapshot, sandbox_snapshot


def _build_bound_construction_app_config(bound_token: _BindingToken | None) -> Any | None:
    """Return the bind-time ``AppConfig`` snapshot pinned to the bound startup settings."""
    if bound_token is None:
        return None
    if bound_token.app_config_snapshot is not None:
        return bound_token.app_config_snapshot
    if bound_token.sandbox_config_snapshot is not None:
        from deerflow.config.app_config import AppConfig

        return AppConfig(sandbox=bound_token.sandbox_config_snapshot)
    return None


def _bind_sandbox_config_with_ownership(
    sandbox_config: "SandboxConfig | Any",
    *,
    descriptor: SandboxProviderDescriptor | None = None,
    app_config: Any | None = None,
    provisional_reuse: bool = False,
) -> tuple[EffectiveSandboxBindingSpec, bool]:
    """Validate and bind *sandbox_config*, returning ``(spec, installed_here)``.

    When *provisional_reuse* is True, reusing an existing active binding counts
    as a pending adoption until the caller either confirms it via
    ``_confirm_sandbox_binding_adoption()`` or releases it via
    ``_release_sandbox_binding_adoption()``. Direct callers (such as
    ``bind_sandbox_config()``) immediately count as confirmed adopters.
    """
    global _active_sandbox_binding, _active_binding_token, _state_generation
    candidate = resolve_and_validate_sandbox_config(sandbox_config, descriptor=descriptor)
    incoming_max_running = _extract_max_running_subagents(app_config) if candidate.provider_id == "aio" else None
    incoming_env = dict(_extract_sandbox_environment_mapping(sandbox_config)) if candidate.provider_id == "aio" else {}
    incoming_ownership = _extract_effective_ownership_key(sandbox_config, app_config, require_context=True) if candidate.provider_id in _OWNERSHIP_PINNING_PROVIDERS else None
    incoming_skills_path = _extract_normalized_skills_container_path(app_config) if candidate.provider_id in _SKILLS_PATH_PINNING_PROVIDERS else None
    conflicting_active: EffectiveSandboxBindingSpec | None = None
    with _provider_lock:
        if _active_sandbox_binding is not None:
            if _active_sandbox_binding == candidate:
                _validate_binding_reuse_compatibility(
                    candidate,
                    incoming_max_running=incoming_max_running,
                    incoming_env=incoming_env,
                    incoming_ownership=incoming_ownership,
                    incoming_skills_path=incoming_skills_path,
                    pinned_token=_active_binding_token,
                )
                if _active_binding_token is not None:
                    if provisional_reuse:
                        _active_binding_token.pending_adopters += 1
                    else:
                        _active_binding_token.confirmed_adopters += 1
                return _active_sandbox_binding, False
            conflicting_active = _active_sandbox_binding
    if conflicting_active is not None:
        raise _build_binding_conflict_error(conflicting_active, candidate)

    from deerflow.config.sandbox_config import SandboxConfig

    app_snapshot, sandbox_snapshot = _snapshot_bound_configs(sandbox_config, app_config)
    if sandbox_snapshot is not None and type(sandbox_config) is not SandboxConfig:
        snapshot_binding = resolve_and_validate_sandbox_config(sandbox_snapshot, descriptor=descriptor)
        if snapshot_binding != candidate:
            raise SandboxConfigValidationError("Sandbox configuration construction snapshot does not resolve to the validated binding.")
    initial_max_running = incoming_max_running
    if initial_max_running is None and candidate.provider_id == "aio" and app_snapshot is not None:
        initial_max_running = _extract_max_running_subagents(app_snapshot)
    _validate_aio_shell_capacity(
        candidate,
        incoming_max_running=initial_max_running,
        incoming_env=incoming_env,
        pinned_token=None,
    )
    new_token = _make_binding_token(
        candidate,
        app_config_snapshot=app_snapshot,
        sandbox_config_snapshot=sandbox_snapshot,
        validated_sandbox_config=sandbox_config,
    )
    with _provider_lock:
        if _active_sandbox_binding is None:
            _active_sandbox_binding = candidate
            _active_binding_token = new_token
            _state_generation += 1
            return candidate, True
        if _active_sandbox_binding == candidate:
            _validate_binding_reuse_compatibility(
                candidate,
                incoming_max_running=incoming_max_running,
                incoming_env=incoming_env,
                incoming_ownership=incoming_ownership,
                incoming_skills_path=incoming_skills_path,
                pinned_token=_active_binding_token,
            )
            if _active_binding_token is not None:
                if provisional_reuse:
                    _active_binding_token.pending_adopters += 1
                else:
                    _active_binding_token.confirmed_adopters += 1
            return _active_sandbox_binding, False
        conflicting_active = _active_sandbox_binding
    raise _build_binding_conflict_error(conflicting_active, candidate)


def _confirm_sandbox_binding_adoption(spec: EffectiveSandboxBindingSpec) -> None:
    """Promote a provisional binding reuse to a confirmed adoption (pure locked in-memory)."""
    with _provider_lock:
        if _active_sandbox_binding is spec and _active_binding_token is not None and _active_binding_token.pending_adopters > 0:
            _active_binding_token.pending_adopters -= 1
            _active_binding_token.confirmed_adopters += 1


def _release_sandbox_binding_adoption(spec: EffectiveSandboxBindingSpec) -> bool:
    """Release a provisional binding reuse after the adopting caller fails.

    If the original creator already attempted rollback while this adopter was
    pending, and no other pending/confirmed adopters or externally borrowed
    live provider remain, completes the deferred rollback (tearing down an
    unborrowed host-warmed provider if present) and returns ``True``.
    """
    global _default_sandbox_provider, _default_sandbox_factory_path, _default_sandbox_provider_binding
    global _active_sandbox_binding, _active_binding_token, _lifecycle_generation, _state_generation
    detached_provider: SandboxProvider | None = None
    with _provider_lock:
        if _active_sandbox_binding is not spec or _active_binding_token is None:
            return False
        if _active_binding_token.pending_adopters > 0:
            _active_binding_token.pending_adopters -= 1
        provider_matches_spec = _default_sandbox_provider is not None and _default_sandbox_provider_binding is spec
        blocked_by_borrowed_provider = provider_matches_spec and _active_binding_token.provider_borrowed
        if _active_binding_token.creator_rolled_back and _active_binding_token.pending_adopters == 0 and _active_binding_token.confirmed_adopters == 0 and not blocked_by_borrowed_provider:
            if provider_matches_spec:
                detached_provider = _default_sandbox_provider
                _default_sandbox_provider = None
                _default_sandbox_factory_path = None
                _default_sandbox_provider_binding = None
            _active_binding_token.rolled_back = True
            _active_sandbox_binding = None
            _active_binding_token = None
            _lifecycle_generation += 1
            _state_generation += 1
            released = True
        else:
            released = False
    if detached_provider is not None:
        _cleanup_detached_provider(detached_provider, reason="abandoned host-warmed sandbox provider")
    return released


def _cleanup_detached_provider(provider: SandboxProvider, *, reason: str) -> None:
    """Tear down a detached provider candidate outside ``_provider_lock`` without masking primary errors."""
    from deerflow.sandbox.lease import discard_sandbox_lease_manager

    try:
        if hasattr(provider, "shutdown"):
            provider.shutdown()
        elif hasattr(provider, "reset"):
            provider.reset()
    except (Exception, SystemExit):
        logger.warning("Failed to shut down %s", reason, exc_info=True)
    finally:
        try:
            discard_sandbox_lease_manager(provider)
        except (Exception, SystemExit):
            logger.warning("Failed to discard lease manager for %s", reason, exc_info=True)


def _shutdown_unadopted_sandbox_binding(spec: EffectiveSandboxBindingSpec) -> bool:
    """Shut down a provider and clear *spec* only when no other caller has adopted *spec*.

    Checks ``_active_sandbox_binding is spec`` and pending/confirmed adopter
    counts atomically under ``_provider_lock`` before detaching any provider or
    binding, so a concurrent client that adopted *spec* (and may have already
    constructed the provider) keeps both intact.
    """
    global _default_sandbox_provider, _default_sandbox_factory_path, _default_sandbox_provider_binding
    global _active_sandbox_binding, _active_binding_token, _lifecycle_generation, _state_generation
    provider: SandboxProvider | None = None
    factory_path: str | None = None
    provider_binding: EffectiveSandboxBindingSpec | None = None
    binding_token: _BindingToken | None = None
    state_gen_at_detach = 0
    blocked_by_adopter = False

    with _provider_lock:
        if _active_sandbox_binding is not spec:
            return False
        provider_matches_spec = _default_sandbox_provider is not None and _default_sandbox_provider_binding is spec
        if _active_binding_token is not None and (_active_binding_token.confirmed_adopters > 0 or _active_binding_token.pending_adopters > 0 or (provider_matches_spec and _active_binding_token.provider_borrowed)):
            _active_binding_token.creator_rolled_back = True
            blocked_by_adopter = True
        else:
            if provider_matches_spec:
                provider = _default_sandbox_provider
                factory_path = _default_sandbox_factory_path
                provider_binding = _default_sandbox_provider_binding
                _default_sandbox_provider = None
                _default_sandbox_factory_path = None
                _default_sandbox_provider_binding = None
            binding_token = _active_binding_token
            if binding_token is not None:
                binding_token.rolled_back = True
            _active_sandbox_binding = None
            _active_binding_token = None
            _lifecycle_generation += 1
            _state_generation += 1
            state_gen_at_detach = _state_generation

    if blocked_by_adopter:
        provider_label = spec.provider_id or "custom"
        logger.warning(
            "Skipping failed-startup teardown of sandbox binding for provider '%s' (%s) because another caller has already adopted the binding",
            provider_label,
            spec.factory_path,
        )
        return False

    if provider is not None:
        teardown = provider.shutdown if hasattr(provider, "shutdown") else (provider.reset if hasattr(provider, "reset") else None)
        if teardown is not None:
            try:
                teardown()
            except BaseException:
                with _provider_lock:
                    if _default_sandbox_provider is None and _active_sandbox_binding is None and _state_generation == state_gen_at_detach:
                        _default_sandbox_provider = provider
                        _default_sandbox_factory_path = factory_path
                        _default_sandbox_provider_binding = provider_binding
                        if binding_token is not None:
                            binding_token.rolled_back = False
                        _active_sandbox_binding = spec
                        _active_binding_token = binding_token
                raise
        from deerflow.sandbox.lease import discard_sandbox_lease_manager

        discard_sandbox_lease_manager(provider)
    return True


def _rollback_sandbox_binding(spec: EffectiveSandboxBindingSpec) -> bool:
    """Roll back a newly-installed uncommitted binding when unshared and unbuilt.

    Per the single-binding rollback contract, only clears ``_active_sandbox_binding``
    when it is still *spec*, no provider has been constructed for it yet, and no
    other caller has adopted the binding.
    """
    global _active_sandbox_binding, _active_binding_token, _lifecycle_generation, _state_generation
    blocked_reason: str | None = None
    with _provider_lock:
        if _active_sandbox_binding is not spec:
            return False
        if _default_sandbox_provider is not None and _default_sandbox_provider_binding is spec:
            if _active_binding_token is not None:
                _active_binding_token.creator_rolled_back = True
            blocked_reason = "a provider instance is already active"
        elif _active_binding_token is not None and (_active_binding_token.confirmed_adopters > 0 or _active_binding_token.pending_adopters > 0):
            _active_binding_token.creator_rolled_back = True
            blocked_reason = "another caller has already adopted the binding"
        else:
            if _active_binding_token is not None:
                _active_binding_token.rolled_back = True
            _active_sandbox_binding = None
            _active_binding_token = None
            _lifecycle_generation += 1
            _state_generation += 1
            return True
    if blocked_reason is not None:
        provider_label = spec.provider_id or "custom"
        logger.warning(
            "Skipping rollback of sandbox binding for provider '%s' (%s) because %s",
            provider_label,
            spec.factory_path,
            blocked_reason,
        )
    return False


def bind_sandbox_config(
    sandbox_config: "SandboxConfig | Any",
    *,
    descriptor: SandboxProviderDescriptor | None = None,
) -> EffectiveSandboxBindingSpec:
    """Validate and bind *sandbox_config* as the single active process-wide sandbox binding.

    Idempotent when an equal ``EffectiveSandboxBindingSpec`` is already bound;
    raises ``SandboxConfigBindingError`` without mutating process state if an
    incompatible configuration is already active. Because validation may lazily
    import and invoke provider hooks, async hosts must run this off the event loop.
    """
    binding, _installed = _bind_sandbox_config_with_ownership(sandbox_config, descriptor=descriptor)
    return binding


def check_sandbox_config_compatible(
    sandbox_config: "SandboxConfig | Any",
    *,
    descriptor: SandboxProviderDescriptor | None = None,
    app_config: Any | None = None,
) -> EffectiveSandboxBindingSpec:
    """Validate *sandbox_config* and verify compatibility with any active binding without mutating state."""
    candidate = resolve_and_validate_sandbox_config(sandbox_config, descriptor=descriptor)
    incoming_max_running = _extract_max_running_subagents(app_config) if candidate.provider_id == "aio" else None
    incoming_env = dict(_extract_sandbox_environment_mapping(sandbox_config)) if candidate.provider_id == "aio" else {}
    incoming_ownership = _extract_effective_ownership_key(sandbox_config, app_config, require_context=True) if candidate.provider_id in _OWNERSHIP_PINNING_PROVIDERS else None
    incoming_skills_path = _extract_normalized_skills_container_path(app_config) if candidate.provider_id in _SKILLS_PATH_PINNING_PROVIDERS else None
    conflicting_active: EffectiveSandboxBindingSpec | None = None
    with _provider_lock:
        if _active_sandbox_binding is None:
            return candidate
        if _active_sandbox_binding == candidate:
            _validate_binding_reuse_compatibility(
                candidate,
                incoming_max_running=incoming_max_running,
                incoming_env=incoming_env,
                incoming_ownership=incoming_ownership,
                incoming_skills_path=incoming_skills_path,
                pinned_token=_active_binding_token,
            )
            return candidate
        conflicting_active = _active_sandbox_binding
    raise _build_binding_conflict_error(conflicting_active, candidate)


def _get_sandbox_provider_internal(*, mark_borrowed: bool, **kwargs) -> SandboxProvider:
    global _default_sandbox_provider, _default_sandbox_factory_path, _default_sandbox_provider_binding, _active_sandbox_binding, _active_binding_token, _lifecycle_generation, _state_generation
    # Fast path: a single locked read so a concurrent reset/shutdown can't null
    # the global between the check and the return.
    with _provider_lock:
        if _default_sandbox_provider is not None:
            if mark_borrowed and _active_binding_token is not None and _default_sandbox_provider_binding is _active_sandbox_binding:
                _active_binding_token.provider_borrowed = True
            return _default_sandbox_provider
        bound = _active_sandbox_binding
        bound_token = _active_binding_token
        observed_generation = _lifecycle_generation

    # Cold start. Resolve + construct outside the lock: validation, dynamic
    # imports, and provider constructors are plugin code and must not run under
    # a non-reentrant lock. Construction may race another caller; reconcile
    # under the lock below. If construction started unbound and the first
    # binding arrives before installation (with its own pinned snapshot, e.g. a
    # higher subagent_runtime.max_running capacity), discard the stale unbound
    # candidate and retry once from the winning binding's snapshot.
    for _attempt in range(2):
        unbound_token: _BindingToken | None = None
        validated_sandbox_config: object | None = None
        if bound is not None:
            target_spec = bound
            construction_app_config = _build_bound_construction_app_config(bound_token)
        else:
            config = get_app_config()
            validated_sandbox_config = config.sandbox
            target_spec = resolve_and_validate_sandbox_config(validated_sandbox_config)
            unbound_app_snapshot, unbound_sandbox_snapshot = _snapshot_bound_configs(config.sandbox, config)
            unbound_token = _make_binding_token(
                target_spec,
                app_config_snapshot=unbound_app_snapshot,
                sandbox_config_snapshot=unbound_sandbox_snapshot,
                validated_sandbox_config=validated_sandbox_config,
            )
            construction_app_config = _build_bound_construction_app_config(unbound_token)
            # Provider constructors read the pushed construction snapshot, so
            # the pending marker must track that snapshot's sandbox instance.
            construction_sandbox = getattr(construction_app_config, "sandbox", None) if construction_app_config is not None else None
            if construction_sandbox is not None:
                validated_sandbox_config = construction_sandbox
        factory_path = target_spec.factory_path
        validation_token = _cold_start_validated_binding.set((target_spec, validated_sandbox_config))
        try:
            cls = resolve_class(factory_path, SandboxProvider)
            if construction_app_config is not None:
                from deerflow.config.app_config import pop_current_app_config, push_current_app_config

                push_current_app_config(construction_app_config)
                try:
                    provider = cls(**kwargs)
                finally:
                    pop_current_app_config()
            else:
                provider = cls(**kwargs)
        finally:
            _cold_start_validated_binding.reset(validation_token)

        orphan: SandboxProvider | None = None
        conflicting_active: EffectiveSandboxBindingSpec | None = None
        rolled_back_during_build = False
        winner: SandboxProvider | None = None
        retry_from_binding = False
        with _provider_lock:
            if _active_sandbox_binding is not None and _active_sandbox_binding != target_spec:
                # Concurrent reset + rebind to incompatible config B happened while
                # we built A. Never install provider A under binding B, and never
                # silently hand back B.
                orphan = provider
                conflicting_active = _active_sandbox_binding
            elif _default_sandbox_provider is not None:
                # Another thread won the provider install race (compatible binding
                # or explicit set_sandbox_provider).
                winner = _default_sandbox_provider
                if mark_borrowed and _active_binding_token is not None and _default_sandbox_provider_binding is _active_sandbox_binding:
                    _active_binding_token.provider_borrowed = True
                orphan = provider
            elif bound_token is not None and bound_token.rolled_back:
                # The binding we read was reset, rolled back, or shut down while
                # this thread was constructing its provider; never re-install it.
                orphan = provider
                rolled_back_during_build = True
            elif _lifecycle_generation != observed_generation:
                # A reset, rollback, or shutdown completed while this unbound cold
                # start was in flight; discard the candidate instead of resurrecting state.
                orphan = provider
                rolled_back_during_build = True
            elif bound is None and _active_sandbox_binding is not None:
                # Construction started unbound, and the first binding arrived
                # before installation. Even when the sandbox specs match, the
                # binding may carry a different startup snapshot (such as
                # subagent_runtime.max_running). Discard the stale unbound
                # candidate and retry once from the winning binding snapshot.
                orphan = provider
                bound = _active_sandbox_binding
                bound_token = _active_binding_token
                observed_generation = _lifecycle_generation
                retry_from_binding = True
            else:
                if _active_sandbox_binding is None:
                    _active_sandbox_binding = target_spec
                    _active_binding_token = unbound_token if unbound_token is not None else _BindingToken()
                _default_sandbox_provider = provider
                _default_sandbox_factory_path = factory_path
                _default_sandbox_provider_binding = _active_sandbox_binding
                if mark_borrowed and _active_binding_token is not None:
                    _active_binding_token.provider_borrowed = True
                _state_generation += 1
                return provider

        # Discard the losing instance outside the lock. For providers with
        # side-effectful constructors (e.g. AioSandboxProvider starts an idle-checker
        # thread), this tears down the orphan so it does not leak — issue #3721.
        if orphan is not None:
            _cleanup_detached_provider(orphan, reason="losing sandbox provider candidate")
        if retry_from_binding:
            # Re-check under the lock before rebuilding in case another caller
            # installed a winner or rolled back/replaced the binding while we
            # cleaned up the stale unbound candidate.
            retry_conflict: EffectiveSandboxBindingSpec | None = None
            retry_rolled_back = False
            with _provider_lock:
                if _active_sandbox_binding is not None and _active_sandbox_binding != bound:
                    retry_conflict = _active_sandbox_binding
                elif _default_sandbox_provider is not None:
                    if mark_borrowed and _active_binding_token is not None and _default_sandbox_provider_binding is _active_sandbox_binding:
                        _active_binding_token.provider_borrowed = True
                    return _default_sandbox_provider
                elif (bound_token is not None and bound_token.rolled_back) or _lifecycle_generation != observed_generation:
                    retry_rolled_back = True
            if retry_conflict is not None:
                raise _build_binding_conflict_error(retry_conflict, bound)
            if retry_rolled_back:
                provider_label = bound.provider_id or "custom"
                raise SandboxConfigBindingError(f"Sandbox binding for provider '{provider_label}' ({bound.factory_path}) was reset, rolled back, or shut down before provider initialization completed.")
            continue
        if rolled_back_during_build:
            provider_label = target_spec.provider_id or "custom"
            raise SandboxConfigBindingError(f"Sandbox binding for provider '{provider_label}' ({target_spec.factory_path}) was reset, rolled back, or shut down before provider initialization completed.")
        if conflicting_active is not None:
            raise _build_binding_conflict_error(conflicting_active, target_spec)
        assert winner is not None
        return winner

    raise AssertionError("unreachable")  # pragma: no cover


def _get_sandbox_provider_for_host_warmup(**kwargs) -> SandboxProvider:
    """Warm up the bound provider for host startup without marking it externally borrowed."""
    return _get_sandbox_provider_internal(mark_borrowed=False, **kwargs)


def get_sandbox_provider(**kwargs) -> SandboxProvider:
    """Get the sandbox provider singleton.

    Returns a cached singleton instance. When a startup sandbox binding is
    active (``get_active_sandbox_binding()``), cold start resolves the provider
    class from that bound ``factory_path`` and temporarily pins
    ``get_app_config()`` to the bound startup configuration snapshot during
    construction so neither hot-reloaded ``config.yaml`` edits nor ambient
    ``push_current_app_config()`` overrides can drift the lazily constructed
    provider away from the binding. Direct unbound cold starts validate and
    bind ``get_app_config().sandbox`` synchronously; async hosts (such as the
    Gateway lifespan) pre-bind off the event loop at startup so serving
    requests never trigger unbound validation on the event loop.

    Use ``reset_sandbox_provider()`` to clear the cache and active binding, or
    ``shutdown_sandbox_provider()`` to properly shut down and clear both.

    Returns:
        A sandbox provider instance.
    """
    return _get_sandbox_provider_internal(mark_borrowed=True, **kwargs)


def reset_sandbox_provider() -> None:
    """Reset the sandbox provider singleton and clear any active sandbox binding.

    This clears the cached instance without calling shutdown directly.
    The next call to `get_sandbox_provider()` will create a new instance.
    Useful for testing or when switching configurations.

    Providers can override `reset()` to clear any module-level state they keep
    alive across instances (for example, `LocalSandboxProvider`'s cached
    `LocalSandbox` singleton). Without it, config/mount changes would not take
    effect on the next acquire().

    A provider override can release active sandboxes during reset.
    Otherwise, active sandboxes become orphaned.
    Do not reuse the detached provider after reset.
    Use `shutdown_sandbox_provider()` for proper cleanup.
    """
    global _default_sandbox_provider, _default_sandbox_factory_path, _default_sandbox_provider_binding, _active_sandbox_binding, _active_binding_token, _lifecycle_generation, _state_generation
    # Detach references under the lock, then run the provider's `reset()`
    # callback outside it (see the `_provider_lock` note).
    with _provider_lock:
        provider = _default_sandbox_provider
        if _active_binding_token is not None:
            _active_binding_token.rolled_back = True
        _default_sandbox_provider = None
        _default_sandbox_factory_path = None
        _default_sandbox_provider_binding = None
        _active_sandbox_binding = None
        _active_binding_token = None
        _lifecycle_generation += 1
        _state_generation += 1
    if provider is not None:
        from deerflow.sandbox.lease import discard_sandbox_lease_manager

        discard_sandbox_lease_manager(provider)
        provider.reset()


def shutdown_sandbox_provider() -> None:
    """Shutdown the provider and clear the active binding, keeping failed cleanup retryable.

    Clears any active sandbox binding unconditionally even when no provider
    instance was allocated yet (lazy binding-only shutdown). If provider
    teardown fails, both the provider and its binding are restored only when no
    concurrent replacement installed a new provider or binding. Provider
    callbacks run outside the registry lock; discard execution leases only
    after successful shutdown.
    """
    global _default_sandbox_provider, _default_sandbox_factory_path, _default_sandbox_provider_binding, _active_sandbox_binding, _active_binding_token, _lifecycle_generation, _state_generation
    # Detach references under the lock, then run the (potentially slow)
    # `shutdown()` callback outside it (see the `_provider_lock` note).
    with _provider_lock:
        provider = _default_sandbox_provider
        factory_path = _default_sandbox_factory_path
        provider_binding = _default_sandbox_provider_binding
        binding = _active_sandbox_binding
        binding_token = _active_binding_token
        if binding_token is not None:
            binding_token.rolled_back = True
        _default_sandbox_provider = None
        _default_sandbox_factory_path = None
        _default_sandbox_provider_binding = None
        _active_sandbox_binding = None
        _active_binding_token = None
        _lifecycle_generation += 1
        _state_generation += 1
        expected_state_generation = _state_generation
    if provider is not None:
        from deerflow.sandbox.lease import discard_sandbox_lease_manager

        if hasattr(provider, "shutdown"):
            try:
                provider.shutdown()
            except BaseException:
                # Keep a failed cleanup reachable for a later shutdown call, without
                # replacing a concurrent reset, rebind, or newly installed provider.
                with _provider_lock:
                    if _default_sandbox_provider is None and _active_sandbox_binding is None and _state_generation == expected_state_generation:
                        if binding_token is not None:
                            binding_token.rolled_back = False
                        _default_sandbox_provider = provider
                        _default_sandbox_factory_path = factory_path
                        _default_sandbox_provider_binding = provider_binding
                        _active_sandbox_binding = binding
                        _active_binding_token = binding_token
                        _state_generation += 1
                raise
            else:
                discard_sandbox_lease_manager(provider)
        else:
            discard_sandbox_lease_manager(provider)


def set_sandbox_provider(provider: SandboxProvider, *, factory_path: str | None = None) -> None:
    """Set a custom sandbox provider instance.

    This allows injecting a custom or mock provider for testing purposes.

    Installing an explicit test provider clears any prior process-wide
    ``EffectiveSandboxBindingSpec``. While an injected provider is installed,
    ``get_sandbox_provider()`` continues returning it on the fast path until
    ``reset_sandbox_provider()`` or ``shutdown_sandbox_provider()`` is called
    (even if a host subsequently binds a sandbox configuration).

    Note: any previously installed provider is replaced but not shut down; the
    caller owns the lifecycle of the instance it is overwriting.

    Args:
        provider: The SandboxProvider instance to use.
        factory_path: Optional ``pkg.mod:Class`` path associated with ``provider``.
    """
    global _default_sandbox_provider, _default_sandbox_factory_path, _default_sandbox_provider_binding, _active_sandbox_binding, _active_binding_token, _state_generation
    normalized_factory_path = factory_path
    if isinstance(factory_path, str) and factory_path.strip():
        try:
            normalized_factory_path = resolve_sandbox_factory_path(factory_path)
        except ValueError:
            normalized_factory_path = factory_path.strip()
    with _provider_lock:
        previous = _default_sandbox_provider
        _default_sandbox_provider = provider
        _default_sandbox_factory_path = normalized_factory_path
        _default_sandbox_provider_binding = None
        _active_sandbox_binding = None
        _active_binding_token = None
        _state_generation += 1
    if previous is not None and previous is not provider:
        from deerflow.sandbox.lease import discard_sandbox_lease_manager

        discard_sandbox_lease_manager(previous)
