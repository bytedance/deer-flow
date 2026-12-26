import asyncio
import signal
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

from deerflow.config import get_app_config
from deerflow.reflection import resolve_class
from deerflow.sandbox.catalog import resolve_sandbox_factory_path
from deerflow.sandbox.exceptions import SandboxRuntimeError
from deerflow.sandbox.lease import run_sync_lifecycle_operation
from deerflow.sandbox.recovery import SandboxFailureEvidence, SandboxInstanceRef
from deerflow.sandbox.sandbox import Sandbox

if TYPE_CHECKING:
    from deerflow.skills.projection import SkillProjectionPaths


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


_default_sandbox_provider: SandboxProvider | None = None
_default_sandbox_factory_path: str | None = None
# Guards every read and write of `(_default_sandbox_provider, _default_sandbox_factory_path)`
# as a single atomic pair. The singleton is
# reachable from more than one OS thread (e.g. the main event loop and the Feishu
# channel thread, which runs its own loop), so a bare check-then-create can double
# initialize the provider, and an unsynchronized reset/shutdown racing a get can
# hand a caller `None` or a torn instance. Every access to the global below takes
# this lock, including the read+return in `get_sandbox_provider()`.
#
# The lock guards only the reference swap. Provider callbacks (`__init__`,
# `reset()`, `shutdown()`) and the dynamic import in `resolve_class()` run
# *outside* the lock: they are plugin-supplied (`config.sandbox.use` resolves to
# an arbitrary class) and may be slow or, worse, re-enter these lifecycle
# functions. Holding a non-reentrant `threading.Lock` across them would
# self-deadlock such a provider and would block every concurrent `get()` during a
# slow teardown. Keeping callbacks off the lock avoids both.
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


def get_sandbox_provider(**kwargs) -> SandboxProvider:
    """Get the sandbox provider singleton.

    Returns a cached singleton instance. Use `reset_sandbox_provider()` to clear
    the cache, or `shutdown_sandbox_provider()` to properly shutdown and clear.

    Returns:
        A sandbox provider instance.
    """
    global _default_sandbox_provider, _default_sandbox_factory_path
    # Fast path: a single locked read so a concurrent reset/shutdown can't null
    # the global between the check and the return.
    with _provider_lock:
        if _default_sandbox_provider is not None:
            return _default_sandbox_provider

    # Cold start. Resolve + construct outside the lock: the import and the
    # provider constructor are plugin code and must not run under a non-reentrant
    # lock. The construction may race another caller; we reconcile under the lock.
    config = get_app_config()
    factory_path = resolve_sandbox_factory_path(config.sandbox.use)
    cls = resolve_class(factory_path, SandboxProvider)
    provider = cls(**kwargs)

    with _provider_lock:
        if _default_sandbox_provider is None:
            _default_sandbox_provider = provider
            _default_sandbox_factory_path = factory_path
            return provider
        # We lost the install race: another thread got there first. `winner` is
        # read under the same lock, so it is always a live instance, never None.
        winner = _default_sandbox_provider

    # Discard the instance we just built (outside the lock). For providers with
    # side-effectful constructors (e.g. AioSandboxProvider starts an idle-checker
    # thread), this tears down the orphan so it does not leak — issue #3721.
    if hasattr(provider, "shutdown"):
        provider.shutdown()
    return winner


def reset_sandbox_provider() -> None:
    """Reset the sandbox provider singleton.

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
    global _default_sandbox_provider, _default_sandbox_factory_path
    # Detach the reference under the lock, then run the provider's `reset()`
    # callback outside it (see the `_provider_lock` note).
    with _provider_lock:
        provider = _default_sandbox_provider
        _default_sandbox_provider = None
        _default_sandbox_factory_path = None
    if provider is not None:
        from deerflow.sandbox.lease import discard_sandbox_lease_manager

        discard_sandbox_lease_manager(provider)
        provider.reset()


def shutdown_sandbox_provider() -> None:
    """Shutdown the provider, keeping failed cleanup reachable for retry.

    A provider installed concurrently takes precedence over a failed instance.
    Provider callbacks run outside the registry lock; discard execution leases
    only after successful shutdown.
    """
    global _default_sandbox_provider, _default_sandbox_factory_path
    # Detach the reference under the lock, then run the (potentially slow)
    # `shutdown()` callback outside it (see the `_provider_lock` note).
    with _provider_lock:
        provider = _default_sandbox_provider
        factory_path = _default_sandbox_factory_path
        _default_sandbox_provider = None
        _default_sandbox_factory_path = None
    if provider is not None and hasattr(provider, "shutdown"):
        from deerflow.sandbox.lease import discard_sandbox_lease_manager

        try:
            provider.shutdown()
        except BaseException:
            # Keep a failed cleanup reachable for a later shutdown call, without
            # replacing a new provider installed while this callback ran.
            with _provider_lock:
                if _default_sandbox_provider is None:
                    _default_sandbox_provider = provider
                    _default_sandbox_factory_path = factory_path
            raise
        else:
            discard_sandbox_lease_manager(provider)


def set_sandbox_provider(provider: SandboxProvider, *, factory_path: str | None = None) -> None:
    """Set a custom sandbox provider instance.

    This allows injecting a custom or mock provider for testing purposes.

    Note: any previously installed provider is replaced but not shut down; the
    caller owns the lifecycle of the instance it is overwriting.

    Args:
        provider: The SandboxProvider instance to use.
        factory_path: Optional ``pkg.mod:Class`` path associated with ``provider``.
    """
    global _default_sandbox_provider, _default_sandbox_factory_path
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
    if previous is not None and previous is not provider:
        from deerflow.sandbox.lease import discard_sandbox_lease_manager

        discard_sandbox_lease_manager(previous)
