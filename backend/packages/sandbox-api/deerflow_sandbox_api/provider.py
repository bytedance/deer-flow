"""Abstract ``SandboxProvider`` contract, skill projection protocol, and offloader hook."""

from __future__ import annotations

import asyncio
import logging
import signal
import threading
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from deerflow_sandbox_api.exceptions import SandboxRuntimeError
from deerflow_sandbox_api.recovery import SandboxFailureEvidence, SandboxInstanceRef
from deerflow_sandbox_api.sandbox import Sandbox


@runtime_checkable
class SkillProjectionPathsProtocol(Protocol):
    """Structural contract for prepared thread skill projection category roots."""

    @property
    def public(self) -> Path: ...

    @property
    def custom(self) -> Path: ...

    @property
    def legacy(self) -> Path: ...

    @property
    def integrations(self) -> Path: ...


SyncLifecycleOffloader = Callable[..., Awaitable[Any]]


logger = logging.getLogger(__name__)


async def _drain_task_after_cancellation(task: asyncio.Future[Any]) -> Any:
    """Wait for ``task`` to finish even if the caller is cancelled again."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


async def _default_sync_lifecycle_offloader(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run blocking lifecycle work in a worker thread without letting cancellation outlive it.

    ``asyncio.to_thread`` cannot stop its worker when the awaiting task is
    cancelled. Standalone callers therefore wait for the worker to finish
    before propagating cancellation so caller cleanup does not release
    sandboxes or remove projections while the worker is still active.
    Repeated cancellation is remembered and propagated only after the worker
    finishes; a late worker failure is logged without replacing the caller's
    cancellation.
    """
    operation_task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(operation_task)
    except asyncio.CancelledError as cancellation:
        try:
            await _drain_task_after_cancellation(operation_task)
        except Exception:
            logger.warning(
                "Cancelled sandbox lifecycle operation failed while draining",
                exc_info=True,
            )
        raise cancellation


_sync_lifecycle_offloader: SyncLifecycleOffloader = _default_sync_lifecycle_offloader


def register_sync_lifecycle_offloader(offloader: SyncLifecycleOffloader | None) -> None:
    """Register host shielded/drained offloader; pass None to restore the standalone shielded asyncio.to_thread offloader."""
    global _sync_lifecycle_offloader
    _sync_lifecycle_offloader = _default_sync_lifecycle_offloader if offloader is None else offloader


async def _run_sync_lifecycle_operation(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    return await _sync_lifecycle_offloader(func, *args, **kwargs)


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
        projection: SkillProjectionPathsProtocol,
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
        projection: SkillProjectionPathsProtocol,
    ) -> None:
        """Async wrapper that keeps lifecycle ownership until sync finishes."""
        await _run_sync_lifecycle_operation(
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
        return await _run_sync_lifecycle_operation(
            self.consume_network_policy_events,
            sandbox_id,
        )

    def deny_pending_network_policy_events(self, sandbox_id: str) -> bool:
        """Atomically deny all unsurfaced trusted-proxy events for a sandbox."""
        del sandbox_id
        return False

    async def deny_pending_network_policy_events_async(self, sandbox_id: str) -> bool:
        return await _run_sync_lifecycle_operation(
            self.deny_pending_network_policy_events,
            sandbox_id,
        )

    def decide_network_policy_request(self, sandbox_id: str, request_id: str, decision: str) -> bool:
        """Apply a user decision to one trusted-proxy event."""
        del sandbox_id, request_id, decision
        return False

    async def decide_network_policy_request_async(self, sandbox_id: str, request_id: str, decision: str) -> bool:
        return await _run_sync_lifecycle_operation(
            self.decide_network_policy_request,
            sandbox_id,
            request_id,
            decision,
        )
