"""Execution-scoped leases for process-local sandbox use.

Provider ownership stores answer which Gateway instance may reap a remote
sandbox.  This module answers a different question: which concurrently running
agent executions inside one Gateway are still using the provider's active
client.  The last execution lease is the only one allowed to call
``SandboxProvider.release``.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, MutableMapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar, copy_context
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from langgraph._internal._constants import CONFIG_KEY_CALL

from deerflow.sandbox.acquire_serialization import AcquireSerializer, AcquireSerializerClosed
from deerflow.sandbox.exceptions import SandboxCapacityExceededError, SandboxNotFoundError, SandboxRuntimeError
from deerflow.sandbox.recovery import SandboxInstanceRef, SandboxRecoveryDrainRequired, supports_instance_recovery

if TYPE_CHECKING:
    from deerflow.sandbox.sandbox import Sandbox
    from deerflow.sandbox.sandbox_provider import SandboxProvider

logger = logging.getLogger(__name__)


SANDBOX_PREWARM_CONTEXT_KEY = "__deerflow_sandbox_prewarm"
SANDBOX_PREWARM_CLEANUP_CONTEXT_KEY = "__deerflow_sandbox_prewarm_cleanup"
_PREWARM_CLEANUP_MARKER = object()
SANDBOX_LEASE_OWNER_CONTEXT_KEY = "sandbox_lease_owner_id"
SANDBOX_COMMAND_SCOPE_CONTEXT_KEY = "sandbox_command_scope_id"
SANDBOX_SERVER_OWNED_CONTEXT_KEYS = frozenset(
    {
        SANDBOX_LEASE_OWNER_CONTEXT_KEY,
        SANDBOX_PREWARM_CONTEXT_KEY,
        SANDBOX_PREWARM_CLEANUP_CONTEXT_KEY,
        SANDBOX_COMMAND_SCOPE_CONTEXT_KEY,
    }
)


async def _drain_task_after_cancellation[T](task: asyncio.Future[T]) -> T:
    """Wait for ``task`` even if the current task is cancelled again.

    Lifecycle reconciliation must keep its serializer until provider work has
    finished. Repeated cancellation is therefore remembered by the caller but
    cannot propagate into the reconciliation task or interrupt this drain.
    """
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


async def _await_lease_cleanup(cleanup: Coroutine[Any, Any, None], failure_warning: str) -> None:
    task = asyncio.create_task(cleanup)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await _drain_task_after_cancellation(task)
        except Exception:
            logger.warning(failure_warning, exc_info=True)
        raise


async def run_sync_lifecycle_operation[T](
    func: Callable[..., T],
    /,
    *args: Any,
    _on_cancel: Callable[[], None] | None = None,
    _executor: ThreadPoolExecutor | None = None,
    **kwargs: Any,
) -> T:
    """Run blocking client work without letting cancellation outlive it.

    ``asyncio.to_thread`` cannot stop its worker when the awaiting task is
    cancelled. Sandbox cleanup must therefore wait for the worker before an
    outer execution/request fence is allowed to release its client holder.
    Repeated cancellation is remembered and propagated only after the worker
    has terminated; a late worker failure is logged without replacing the
    caller's cancellation.
    """
    operation_task: asyncio.Future[T]
    if _executor is None:
        operation_task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    else:
        operation_task = asyncio.get_running_loop().run_in_executor(_executor, copy_context().run, partial(func, *args, **kwargs))
    try:
        return await asyncio.shield(operation_task)
    except asyncio.CancelledError as cancellation:
        if _on_cancel is not None:
            try:
                _on_cancel()
            except Exception:
                logger.warning("Could not signal cancelled sandbox command", exc_info=True)
        try:
            await _drain_task_after_cancellation(operation_task)
        except Exception:
            logger.warning(
                "Cancelled sandbox client operation failed while draining",
                exc_info=True,
            )
        raise cancellation


def can_reuse_cached_sandbox(provider: SandboxProvider, ref: SandboxInstanceRef) -> bool:
    """Validate a scope-checked client when the provider declares a reuse probe."""
    check = getattr(type(provider), "check_cached_sandbox", None)
    return check is None or check(provider, ref) is not False


async def can_reuse_cached_sandbox_async(provider: SandboxProvider, ref: SandboxInstanceRef) -> bool:
    """Drain the optional reuse probe before cancellation releases the outer holder."""
    check_async = getattr(type(provider), "check_cached_sandbox_async", None)
    if check_async is not None:
        return await check_async(provider, ref) is not False
    check = getattr(type(provider), "check_cached_sandbox", None)
    return check is None or await run_sync_lifecycle_operation(check, provider, ref) is not False


@dataclass(slots=True)
class SandboxClientLease:
    """One bounded caller's process-local hold on a sandbox client."""

    sandbox: Sandbox | None
    sandbox_id: str
    owner_id: str | None
    provider: SandboxProvider

    async def release(self) -> None:
        """Drop this holder after its final sandbox operation has drained."""
        if self.owner_id is None:
            return
        owner_id = self.owner_id
        manager = get_sandbox_lease_manager(self.provider)
        if self.sandbox is not None and supports_instance_recovery(self.provider):
            await manager.release_async(owner_id, expected_ref=SandboxInstanceRef(self.sandbox_id, self.sandbox))
        else:
            await manager.release_async(owner_id)
        self.owner_id = None

    async def run_sync[T](self, func: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
        """Run one blocking client operation inside this lease boundary."""
        return await run_sync_lifecycle_operation(func, *args, **kwargs)


async def acquire_sandbox_client_lease(
    provider: SandboxProvider,
    thread_id: str,
    *,
    user_id: str,
    owner_prefix: str,
    release_on_last: bool = True,
) -> SandboxClientLease:
    """Acquire a unique holder and resolve its process-local client.

    This is the non-HTTP counterpart of Gateway request leases. Callers must
    keep the returned object through their last sandbox operation and release
    it in ``finally``. ``release_on_last=False`` is appropriate for upload
    synchronization: the upload fences a concurrent run but does not itself
    request that the warm sandbox be parked.
    """
    owner_id = f"{owner_prefix}:{uuid.uuid4()}"
    manager = get_sandbox_lease_manager(provider)
    if supports_instance_recovery(provider):
        ref = await manager.acquire_ref_async(owner_id, thread_id, user_id=user_id, release_on_last=release_on_last)
        return SandboxClientLease(ref.sandbox, ref.sandbox_id, owner_id, provider)
    sandbox_id = await manager.acquire_async(
        owner_id,
        thread_id,
        user_id=user_id,
        release_on_last=release_on_last,
    )
    try:
        sandbox = provider.get(sandbox_id)
    except BaseException:
        await manager.release_async(owner_id)
        raise
    return SandboxClientLease(
        sandbox=sandbox,
        sandbox_id=sandbox_id,
        owner_id=owner_id,
        provider=provider,
    )


type _LeaseResource = str | SandboxInstanceRef


def _resource_id(resource: _LeaseResource) -> str:
    return resource.sandbox_id if isinstance(resource, SandboxInstanceRef) else resource


@dataclass(frozen=True)
class _LeaseBinding:
    resource: _LeaseResource
    thread_key: tuple[str, str]
    release_on_last: bool = True


@dataclass(slots=True)
class _InstanceReturn:
    owner_id: str
    thread_key: tuple[str, str]


@dataclass(slots=True)
class _AsyncAcquireGroup:
    callers: int = 0
    capacity_error: SandboxCapacityExceededError | None = None


def _snapshot_capacity_error(error: SandboxCapacityExceededError) -> SandboxCapacityExceededError | None:
    try:
        details = deepcopy(error.details)
    except Exception:
        # A custom provider may attach diagnostics that cannot be copied.
        logger.debug("Could not copy sandbox capacity error details", exc_info=True)
        return None
    # A provider may use an exception subclass with a different constructor.
    snapshot = SandboxCapacityExceededError(
        error.message,
        active=error.active,
        warm=error.warm,
        reserved=error.reserved,
        transitioning=error.transitioning,
        replicas=error.replicas,
        retry_after_seconds=error.retry_after_seconds,
        reason=error.reason,
    )
    snapshot.details = details
    return snapshot


@dataclass(slots=True)
class _ClientLifecycleObservation:
    revision: int = 0
    readers: int = 0
    id_revision: int = 0
    instance_revisions: dict[SandboxInstanceRef, int] = field(default_factory=dict)

    def note_teardown(self, resource: _LeaseResource) -> None:
        self.revision += 1
        if isinstance(resource, SandboxInstanceRef):
            self.instance_revisions[resource] = self.revision
        else:
            self.id_revision = self.revision

    def retired_since(self, ref: SandboxInstanceRef, revision: int) -> bool:
        return self.id_revision > revision or self.instance_revisions.get(ref, 0) > revision


class SandboxClientTeardownInProgressError(RuntimeError):
    """A new holder must wait until the reserved client lifecycle finishes."""

    def __init__(self, sandbox_id: str):
        super().__init__(f"sandbox {sandbox_id} is reserved for teardown; retry after cleanup completes")
        self.sandbox_id = sandbox_id


class SandboxClientUnavailableError(SandboxNotFoundError):
    """Admission failed without a new holder; its acquire was reconciled.

    Existing borrowers can still defer provider release. This subtype lets
    request callers distinguish that reconciled failure from provider errors.
    """

    def __init__(self, sandbox_id: str):
        super().__init__("Sandbox not found after acquisition", sandbox_id=sandbox_id)


class SandboxLeaseManager:
    """Coordinate active agent users of one sandbox provider.

    Lifecycle transitions are serialized per user/thread key.  Metadata is
    protected separately so unrelated threads do not block each other's slow
    provider operations.
    """

    def __init__(self, provider: SandboxProvider):
        self._provider = provider
        self._instance_leases = supports_instance_recovery(provider)
        self._metadata_lock = threading.RLock()
        self._serializer = AcquireSerializer[tuple[str, str]](
            thread_name_prefix="sandbox-execution-lease",
        )
        # Both other pools can be full of work that needs this scope lock.
        # Submit only cleanup work here, after any wait for the lock.
        self._cleanup_executor = ThreadPoolExecutor(thread_name_prefix="sandbox-lease-cleanup")
        self._closed = False
        # A capacity failure can detach a group before all its callers exit.
        # Count callers independently so close() cannot strand a late rollback.
        self._pending_async_acquires = 0
        self._async_acquires: dict[tuple[str, str], _AsyncAcquireGroup] = {}
        self._bindings_by_owner: dict[str, _LeaseBinding] = {}
        self._owners_by_sandbox: dict[_LeaseResource, set[str]] = {}
        self._release_pending_by_sandbox: set[_LeaseResource] = set()
        # An execution may have left while its requested return is still queued
        # or has failed. Its exact client remains retryable across id reuse.
        self._instance_returns: dict[SandboxInstanceRef, _InstanceReturn] = {}
        self._failed_by_scope: dict[tuple[str, str], set[SandboxInstanceRef]] = {}
        self._teardowns_by_sandbox: dict[_LeaseResource, tuple[int, int]] = {}
        self._client_lifecycle_observations: dict[str, _ClientLifecycleObservation] = {}

    @staticmethod
    def _thread_key(thread_id: str, user_id: str) -> tuple[str, str]:
        return user_id, thread_id

    @asynccontextmanager
    async def _hold_async_acquire(self, key: tuple[str, str]) -> AsyncIterator[_AsyncAcquireGroup]:
        # Enroll before waiting for the serializer, so queued callers can see
        # a capacity failure even if the provider never installs a binding.
        with self._metadata_lock:
            if self._closed:
                raise AcquireSerializerClosed("Sandbox lease manager is closed")
            group = self._async_acquires.setdefault(key, _AsyncAcquireGroup())
            group.callers += 1
            self._pending_async_acquires += 1
        try:
            async with self._serializer.hold_async(key):
                yield group
        finally:
            with self._metadata_lock:
                group.callers -= 1
                if group.callers == 0 and self._async_acquires.get(key) is group:
                    del self._async_acquires[key]
                self._pending_async_acquires -= 1
                shutdown = self._closed and self._pending_async_acquires == 0
            if shutdown:
                self._cleanup_executor.shutdown(wait=False)

    def _request_return_locked(self, resource: _LeaseResource, owner_id: str, key: tuple[str, str]) -> None:
        self._release_pending_by_sandbox.add(resource)
        if isinstance(resource, SandboxInstanceRef):
            self._instance_returns.setdefault(resource, _InstanceReturn(owner_id, key))

    def _remove_binding_locked(
        self,
        owner_id: str,
        *,
        request_release: bool = True,
    ) -> tuple[_LeaseBinding | None, bool]:
        binding = self._bindings_by_owner.pop(owner_id, None)
        if binding is None:
            return None, False
        if request_release and binding.release_on_last:
            # Closing responsibility belongs to the sandbox lifecycle, not to
            # whichever holder happens to finish last. A normal owner may
            # leave while a fork/upload borrower is still using the client;
            # remember its close request until every holder is gone.
            self._request_return_locked(binding.resource, owner_id, binding.thread_key)
        owners = self._owners_by_sandbox.get(binding.resource)
        if owners is None:
            release_provider = binding.resource in self._release_pending_by_sandbox
            return binding, release_provider
        owners.discard(owner_id)
        if owners:
            return binding, False
        self._owners_by_sandbox.pop(binding.resource, None)
        release_provider = binding.resource in self._release_pending_by_sandbox
        return binding, release_provider

    def _bind_locked(
        self,
        owner_id: str,
        resource: _LeaseResource,
        key: tuple[str, str],
        *,
        release_on_last: bool,
    ) -> tuple[_LeaseBinding | None, bool]:
        if self._reservation_conflicts(resource) or isinstance(resource, SandboxInstanceRef) and self._return_failed(resource):
            raise SandboxClientTeardownInProgressError(_resource_id(resource))
        existing = self._bindings_by_owner.get(owner_id)
        if existing is not None and existing.thread_key != key:
            raise RuntimeError(f"Sandbox lease owner {owner_id!r} cannot move between thread identities")
        if existing is not None and existing.resource == resource:
            # Ownership is monotonic for one execution. A normal owner may
            # later encounter a fork-restored view, but must not lose its
            # responsibility to park the provider. A borrowed owner can be
            # upgraded when it later performs a normal acquisition.
            if release_on_last and not existing.release_on_last:
                self._bindings_by_owner[owner_id] = _LeaseBinding(
                    resource=resource,
                    thread_key=key,
                    release_on_last=True,
                )
            return None, False

        release_previous = False
        previous: _LeaseBinding | None = None
        if existing is not None:
            previous, release_previous = self._remove_binding_locked(owner_id)

        self._bindings_by_owner[owner_id] = _LeaseBinding(
            resource=resource,
            thread_key=key,
            release_on_last=release_on_last,
        )
        self._owners_by_sandbox.setdefault(resource, set()).add(owner_id)

        return previous, release_previous

    def _release_unbound_acquire(self, resource: _LeaseResource, owner_id: str, key: tuple[str, str]) -> None:
        """Undo a cancelled acquire when no admitted execution uses its result.

        The caller must still hold the serializer for the originating thread
        key.  That makes the owner check and provider release one transition:
        another execution for the same thread cannot bind the sandbox between
        them.
        """
        with self._metadata_lock:
            # An unbound/cancelled acquire still owns cleanup responsibility.
            # A fork may already have borrowed its client with release_on_last
            # disabled; preserve the request until that borrower also drains.
            self._request_return_locked(resource, owner_id, key)
        self._release_if_idle(resource, owner_id)

    async def _release_unbound_acquire_async(self, resource: _LeaseResource, owner_id: str, key: tuple[str, str]) -> None:
        # We still hold the scope lock. Every default worker may be waiting
        # for that lock in a synchronous read-before-write check.
        await run_sync_lifecycle_operation(self._release_unbound_acquire, resource, owner_id, key, _executor=self._cleanup_executor)

    def _reservation_conflicts(self, resource: _LeaseResource, *, worker: int | None = None) -> bool:
        """A legacy id-only teardown excludes every generation with that id."""
        for key, (holder, _) in self._teardowns_by_sandbox.items():
            if holder == worker or _resource_id(key) != _resource_id(resource):
                continue
            if isinstance(key, str) or isinstance(resource, str) or key == resource:
                return True
        return False

    @contextmanager
    def reserve_idle_teardown(self, sandbox_id: _LeaseResource) -> Iterator[bool]:
        """Exclude new holders while this provider retires or parks a client.

        Exact references only fence their own generation. Legacy callers that
        identify the resource by id must exclude every holder with that id.
        Provider cleanup may nest on one worker; no provider IO runs under the
        metadata lock.
        """
        worker = threading.get_ident()
        resource = sandbox_id
        sandbox_id = _resource_id(resource)
        with self._metadata_lock:
            has_holders = bool(self._owners_by_sandbox.get(resource) or self._owners_by_sandbox.get(sandbox_id))
            if isinstance(resource, str) and self._instance_leases:
                has_holders = has_holders or any(_resource_id(key) == resource for key in self._owners_by_sandbox)
            granted = not has_holders and not self._reservation_conflicts(resource, worker=worker)
            if granted:
                current = self._teardowns_by_sandbox.get(resource)
                if current is None and (observation := self._client_lifecycle_observations.get(sandbox_id)) is not None:
                    observation.note_teardown(resource)
                self._teardowns_by_sandbox[resource] = (worker, current[1] + 1 if current else 1)
        try:
            yield granted
        finally:
            if granted:
                pending: list[SandboxInstanceRef] = []
                with self._metadata_lock:
                    _, depth = self._teardowns_by_sandbox[resource]
                    if depth == 1:
                        del self._teardowns_by_sandbox[resource]
                        # A scoped lookup may have begun while this generation
                        # was already being parked and still hold its old client.
                        if (observation := self._client_lifecycle_observations.get(sandbox_id)) is not None:
                            observation.note_teardown(resource)
                        # A cancelled or refused acquire can owe a release but
                        # have no holder whose exit will retry it. The outermost
                        # conflicting teardown takes over after it drains.
                        pending = [
                            ref
                            for ref in self._release_pending_by_sandbox
                            if isinstance(ref, SandboxInstanceRef) and ref.sandbox_id == sandbox_id and (isinstance(resource, str) or resource == ref) and not self._return_failed(ref) and not self._reservation_conflicts(ref)
                        ]
                    else:
                        self._teardowns_by_sandbox[resource] = (worker, depth - 1)
                for ref in pending:
                    try:
                        self._release_if_idle(ref)
                    except Exception:
                        logger.exception("Could not settle a deferred sandbox instance release: %s", ref.sandbox_id)

    @contextmanager
    def _observe_client_lifecycle(self, sandbox_id: str) -> Iterator[tuple[_ClientLifecycleObservation, int]]:
        """Keep teardown history only while a client lookup is in flight."""
        with self._metadata_lock:
            if sandbox_id in self._teardowns_by_sandbox:
                raise SandboxClientTeardownInProgressError(sandbox_id)
            observation = self._client_lifecycle_observations.setdefault(sandbox_id, _ClientLifecycleObservation())
            observation.readers += 1
            revision = observation.revision
        try:
            yield observation, revision
        finally:
            with self._metadata_lock:
                observation.readers -= 1
                if observation.readers == 0:
                    del self._client_lifecycle_observations[sandbox_id]

    def _lookup_cached_client(self, sandbox_id: str, key: tuple[str, str], *, allow_unscoped_borrow: bool) -> Sandbox | None:
        if allow_unscoped_borrow:
            return self._provider.get(sandbox_id)
        return self._provider.get_scoped(sandbox_id, thread_id=key[1], user_id=key[0])

    def _lookup_cached_instance(self, sandbox_id: str, key: tuple[str, str], *, allow_unscoped_borrow: bool) -> SandboxInstanceRef | None:
        sandbox = self._lookup_cached_client(sandbox_id, key, allow_unscoped_borrow=allow_unscoped_borrow)
        return SandboxInstanceRef(sandbox_id, sandbox) if sandbox is not None else None

    def _bind_live_client(
        self,
        owner_id: str,
        resource: _LeaseResource,
        key: tuple[str, str],
        *,
        release_on_last: bool,
        allow_unscoped_borrow: bool,
    ) -> tuple[SandboxInstanceRef, _LeaseBinding | None, bool] | None:
        sandbox_id = _resource_id(resource)
        with self._observe_client_lifecycle(sandbox_id) as (observation, revision):
            sandbox = self._lookup_cached_client(sandbox_id, key, allow_unscoped_borrow=allow_unscoped_borrow)
            with self._metadata_lock:
                # A fork's different serializer cannot protect its earlier
                # lookup from a parent finishing teardown before this bind.
                if sandbox is None:
                    return None
                ref = SandboxInstanceRef(sandbox_id, sandbox)
                if observation.retired_since(ref, revision) or isinstance(resource, SandboxInstanceRef) and resource != ref:
                    return None
                previous, release_previous = self._bind_locked(owner_id, ref if self._instance_leases else sandbox_id, key, release_on_last=release_on_last)
                return ref, previous, release_previous

    def _return_failed(self, ref: SandboxInstanceRef) -> bool:
        request = self._instance_returns.get(ref)
        return request is not None and ref in self._failed_by_scope.get(request.thread_key, ())

    def _release_if_idle(self, resource: _LeaseResource, owner_id: str | None = None) -> None:
        with self._metadata_lock:
            if resource not in self._release_pending_by_sandbox:
                return
            if owner_id is not None and isinstance(resource, SandboxInstanceRef):
                self._instance_returns[resource].owner_id = owner_id
        with self.reserve_idle_teardown(resource) as reserved:
            if not reserved:
                return
            with self._metadata_lock:
                if resource not in self._release_pending_by_sandbox:
                    return
                self._release_pending_by_sandbox.remove(resource)
            if isinstance(resource, SandboxInstanceRef):
                try:
                    self._provider.release_instance(resource)
                except BaseException:
                    # Fence this generation before relinquishing the reservation.
                    # The next same-scope admission or an explicit retry settles
                    # the return; reservation exit must not recurse on a failure.
                    with self._metadata_lock:
                        self._release_pending_by_sandbox.add(resource)
                        scope = self._instance_returns[resource].thread_key
                        self._failed_by_scope.setdefault(scope, set()).add(resource)
                    raise
                with self._metadata_lock:
                    # A rollback that overlapped this return can only refer to
                    # this same client. Its request is satisfied by this success.
                    self._release_pending_by_sandbox.discard(resource)
                    request = self._instance_returns.pop(resource)
                    failures = self._failed_by_scope.get(request.thread_key)
                    if failures is not None:
                        failures.discard(resource)
                        if not failures:
                            del self._failed_by_scope[request.thread_key]
            else:
                self._provider.release(resource)

    def _failed_scope_returns(self, key: tuple[str, str]) -> list[SandboxInstanceRef]:
        with self._metadata_lock:
            return list(self._failed_by_scope.get(key, ()))

    def _settle_returns(self, refs: list[SandboxInstanceRef]) -> None:
        for ref in refs:
            self._release_if_idle(ref)

    def _active_owner_binding(
        self,
        owner_id: str,
        key: tuple[str, str],
        *,
        release_on_last: bool,
    ) -> SandboxInstanceRef | None:
        """Return one live owner binding while the caller holds ``key``.

        Middleware may retain a checkpointed id before the provider discovers
        that its local client is gone. Treat that owner binding as stale so a
        later acquire rebuilds it instead of preserving an unusable id.
        """
        with self._metadata_lock:
            existing = self._bindings_by_owner.get(owner_id)
        if existing is None:
            return None
        if existing.thread_key != key:
            raise RuntimeError(f"Sandbox lease owner {owner_id!r} cannot move between thread identities")
        sandbox_id = _resource_id(existing.resource)
        sandbox = self._provider.get(sandbox_id)
        if sandbox is not None and (not isinstance(existing.resource, SandboxInstanceRef) or sandbox is existing.resource.sandbox):
            if release_on_last and not existing.release_on_last:
                with self._metadata_lock:
                    if self._bindings_by_owner.get(owner_id) == existing:
                        self._bindings_by_owner[owner_id] = _LeaseBinding(
                            resource=existing.resource,
                            thread_key=existing.thread_key,
                            release_on_last=True,
                        )
            return SandboxInstanceRef(sandbox_id, sandbox)

        # A generation-aware binding retains cleanup responsibility for its old
        # client until this owner rebinds or exits, even if replacement fails.
        if not isinstance(existing.resource, SandboxInstanceRef):
            with self._metadata_lock:
                if self._bindings_by_owner.get(owner_id) == existing:
                    self._remove_binding_locked(owner_id, request_release=False)
        return None

    def _relinquish_sealed_instance(self, owner_id: str, key: tuple[str, str], ref: SandboxInstanceRef) -> bool:
        """Drop only this holder when its verified, sealed client has no active IO.

        The caller holds the per-scope serializer. The provider owns physical
        cleanup of the sealed generation. Sending shell cleanup through its
        old endpoint could reach an unrelated replacement.
        """
        owners = [owner_id]
        lease = _tool_lease.get()
        if lease is not None and lease.graph_owners.get(self) == owner_id:
            # A tool reacquiring its own sealed client can surrender its
            # borrower along with its graph holder. Concurrent tools retain
            # their independent holders until they finish or reacquire.
            owners.append(lease.owner)
        with self._metadata_lock:
            matching = [owner for owner in owners if (binding := self._bindings_by_owner.get(owner)) and binding.thread_key == key and binding.resource == ref]
            if not matching:
                return False
            for owner in matching:
                _, release_provider = self._remove_binding_locked(owner)
            has_other_holders = bool(self._owners_by_sandbox.get(ref))
        if release_provider:
            self._release_if_idle(ref, owner_id)
        return not has_other_holders

    async def _provider_acquire_async(self, owner_id: str, key: tuple[str, str]) -> _LeaseResource:
        user_id, thread_id = key
        if not self._instance_leases:
            return await self._provider.acquire_async(thread_id, user_id=user_id)
        try:
            return await self._provider.acquire_instance_async(thread_id, user_id=user_id)
        except SandboxRecoveryDrainRequired as exc:
            if not await run_sync_lifecycle_operation(self._relinquish_sealed_instance, owner_id, key, exc.ref):
                raise
        return await self._provider.acquire_instance_async(thread_id, user_id=user_id)

    async def _acquire_with_capacity_result(self, owner_id: str, key: tuple[str, str], group: _AsyncAcquireGroup) -> _LeaseResource:
        try:
            return await self._provider_acquire_async(owner_id, key)
        except SandboxCapacityExceededError as error:
            if error.reason in ("capacity", "capacity_backend", "capacity_initializing"):
                snapshot = _snapshot_capacity_error(error)
                if snapshot is not None:
                    with self._metadata_lock:
                        # A waiter retrying after a failed snapshot can belong
                        # to an older group that has already been removed.
                        if self._async_acquires.get(key) is group:
                            group.capacity_error = snapshot
                            del self._async_acquires[key]
            raise

    def _acquire_and_bind(
        self,
        owner_id: str,
        thread_id: str,
        user_id: str,
        key: tuple[str, str],
        *,
        release_on_last: bool,
    ) -> SandboxInstanceRef:
        if self._instance_leases:
            try:
                resource = self._provider.acquire_instance(thread_id, user_id=user_id)
            except SandboxRecoveryDrainRequired as exc:
                if not self._relinquish_sealed_instance(owner_id, key, exc.ref):
                    raise
                resource = self._provider.acquire_instance(thread_id, user_id=user_id)
        else:
            resource = self._provider.acquire(thread_id, user_id=user_id)
        try:
            # Observe after acquire: its own inline replacement may legitimately
            # have torn down the old generation with this same logical id.
            binding = self._bind_live_client(owner_id, resource, key, release_on_last=release_on_last, allow_unscoped_borrow=True)
            if binding is None:
                raise SandboxClientUnavailableError(_resource_id(resource))
            ref, previous, release_previous = binding
        except BaseException:
            self._release_unbound_acquire(resource, owner_id, key)
            raise
        if release_previous and previous is not None:
            self._release_if_idle(previous.resource, owner_id)
        return ref

    async def _acquire_and_bind_async(
        self,
        owner_id: str,
        thread_id: str,
        user_id: str,
        key: tuple[str, str],
        group: _AsyncAcquireGroup,
        *,
        release_on_last: bool,
    ) -> SandboxInstanceRef:
        if group.capacity_error is not None and (snapshot := _snapshot_capacity_error(group.capacity_error)) is not None:
            # Each caller raises its own exception so tracebacks stay separate.
            raise snapshot
        acquire_task = asyncio.create_task(self._acquire_with_capacity_result(owner_id, key, group))
        try:
            resource = await asyncio.shield(acquire_task)
        except asyncio.CancelledError as cancellation:
            # Provider implementations commonly offload container startup to a
            # worker thread, which cannot be stopped by cancelling the awaiter.
            # Reconcile the result before relinquishing the serializer.
            try:
                resource = await _drain_task_after_cancellation(acquire_task)
            except Exception:
                logger.warning(
                    "Cancelled sandbox acquire failed during reconciliation",
                    exc_info=True,
                )
                raise cancellation
            rollback_task = asyncio.create_task(self._release_unbound_acquire_async(resource, owner_id, key))
            try:
                await _drain_task_after_cancellation(rollback_task)
            except Exception:
                logger.warning(
                    "Cancelled sandbox acquire rollback failed during reconciliation",
                    exc_info=True,
                )
            raise cancellation
        try:
            binding = self._bind_live_client(owner_id, resource, key, release_on_last=release_on_last, allow_unscoped_borrow=True)
            if binding is None:
                raise SandboxClientUnavailableError(_resource_id(resource))
            ref, previous, release_previous = binding
        except BaseException:
            await self._release_unbound_acquire_async(resource, owner_id, key)
            raise
        if release_previous and previous is not None:
            await run_sync_lifecycle_operation(
                self._release_if_idle,
                previous.resource,
                owner_id,
            )
        return ref

    def _retain_binding(self, owner_id: str, sandbox_id: _LeaseResource, key: tuple[str, str], *, release_on_last: bool) -> tuple[_LeaseBinding | None, bool]:
        if self._instance_leases:
            # retain() attaches to an explicitly supplied, trusted client id.
            # Checkpoint restoration uses reuse_or_acquire_ref() and its scoped lookup.
            binding = self._bind_live_client(owner_id, sandbox_id, key, release_on_last=release_on_last, allow_unscoped_borrow=True)
            if binding is None:
                raise SandboxNotFoundError("Cannot retain an unavailable sandbox", sandbox_id=_resource_id(sandbox_id))
            _, previous, release_previous = binding
            return previous, release_previous
        with self._metadata_lock:
            return self._bind_locked(owner_id, _resource_id(sandbox_id), key, release_on_last=release_on_last)

    def retain(
        self,
        owner_id: str,
        sandbox_id: _LeaseResource,
        *,
        thread_id: str,
        user_id: str,
        release_on_last: bool = True,
    ) -> None:
        """Attach an execution to a trusted sandbox ID or an exact client reference.

        ``release_on_last=False`` is for a borrower: it fences the client and
        owns command-scope cleanup without requesting a park itself. A normal
        owner's earlier park request can still be deferred until it drains.
        """
        key = self._thread_key(thread_id, user_id)
        with self._serializer.hold(key):
            previous, release_previous = self._retain_binding(owner_id, sandbox_id, key, release_on_last=release_on_last)
            if release_previous and previous is not None:
                self._release_if_idle(previous.resource, owner_id)

    async def retain_async(
        self,
        owner_id: str,
        sandbox_id: _LeaseResource,
        *,
        thread_id: str,
        user_id: str,
        release_on_last: bool = True,
    ) -> None:
        """Async attach without blocking the event loop on a lifecycle lock."""
        key = self._thread_key(thread_id, user_id)
        async with self._serializer.hold_async(key):
            previous, release_previous = self._retain_binding(owner_id, sandbox_id, key, release_on_last=release_on_last)
            if release_previous and previous is not None:
                await run_sync_lifecycle_operation(
                    self._release_if_idle,
                    previous.resource,
                    owner_id,
                )

    def acquire(
        self,
        owner_id: str,
        thread_id: str,
        *,
        user_id: str,
        release_on_last: bool = True,
    ) -> str:
        ref = self.acquire_ref(owner_id, thread_id, user_id=user_id, release_on_last=release_on_last)
        return ref.sandbox_id

    def reuse_or_acquire(
        self,
        owner_id: str,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
        release_on_last: bool = True,
        acquire_release_on_last: bool = True,
        allow_unscoped_borrow: bool = False,
    ) -> str:
        ref = self.reuse_or_acquire_ref(owner_id, sandbox_id, thread_id=thread_id, user_id=user_id, release_on_last=release_on_last, acquire_release_on_last=acquire_release_on_last, allow_unscoped_borrow=allow_unscoped_borrow)
        return ref.sandbox_id

    async def acquire_async(
        self,
        owner_id: str,
        thread_id: str,
        *,
        user_id: str,
        release_on_last: bool = True,
    ) -> str:
        ref = await self.acquire_ref_async(owner_id, thread_id, user_id=user_id, release_on_last=release_on_last)
        return ref.sandbox_id

    async def reuse_or_acquire_async(
        self,
        owner_id: str,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
        release_on_last: bool = True,
        acquire_release_on_last: bool = True,
        allow_unscoped_borrow: bool = False,
    ) -> str:
        ref = await self.reuse_or_acquire_ref_async(owner_id, sandbox_id, thread_id=thread_id, user_id=user_id, release_on_last=release_on_last, acquire_release_on_last=acquire_release_on_last, allow_unscoped_borrow=allow_unscoped_borrow)
        return ref.sandbox_id

    def acquire_ref(
        self,
        owner_id: str,
        thread_id: str,
        *,
        user_id: str,
        release_on_last: bool = True,
    ) -> SandboxInstanceRef:
        """Acquire and bind a sandbox, idempotently for one execution owner."""
        key = self._thread_key(thread_id, user_id)
        with self._serializer.hold(key):
            if self._instance_leases:
                self._settle_returns(self._failed_scope_returns(key))
            existing_ref = self._active_owner_binding(
                owner_id,
                key,
                release_on_last=release_on_last,
            )
            if existing_ref is not None and can_reuse_cached_sandbox(self._provider, existing_ref):
                return existing_ref
            return self._acquire_and_bind(
                owner_id,
                thread_id,
                user_id,
                key,
                release_on_last=release_on_last,
            )

    def reuse_or_acquire_ref(
        self,
        owner_id: str,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
        release_on_last: bool = True,
        acquire_release_on_last: bool = True,
        allow_unscoped_borrow: bool = False,
    ) -> SandboxInstanceRef:
        """Atomically restore a scoped sandbox or acquire a replacement.

        Ordinary checkpoint ids must match ``user_id`` and ``thread_id``.
        Server-created fork wrappers may set ``allow_unscoped_borrow`` with
        ``release_on_last=False`` to share a parent's live client. If that
        client is gone, the replacement is owned normally unless
        ``acquire_release_on_last`` is also disabled.
        """
        key = self._thread_key(thread_id, user_id)
        with self._serializer.hold(key):
            if self._instance_leases:
                self._settle_returns(self._failed_scope_returns(key))
            existing_ref = self._active_owner_binding(
                owner_id,
                key,
                release_on_last=release_on_last,
            )
            if existing_ref is not None and can_reuse_cached_sandbox(self._provider, existing_ref):
                return existing_ref

            binding = None
            cached_ref = self._lookup_cached_instance(sandbox_id, key, allow_unscoped_borrow=allow_unscoped_borrow) if self._instance_leases else None
            if not self._instance_leases or (cached_ref is not None and can_reuse_cached_sandbox(self._provider, cached_ref)):
                binding = self._bind_live_client(owner_id, cached_ref or sandbox_id, key, release_on_last=release_on_last, allow_unscoped_borrow=allow_unscoped_borrow)
            if binding is not None:
                ref, previous, release_previous = binding
                if release_previous and previous is not None:
                    self._release_if_idle(previous.resource, owner_id)
                return ref

            return self._acquire_and_bind(
                owner_id,
                thread_id,
                user_id,
                key,
                release_on_last=acquire_release_on_last,
            )

    async def acquire_ref_async(
        self,
        owner_id: str,
        thread_id: str,
        *,
        user_id: str,
        release_on_last: bool = True,
    ) -> SandboxInstanceRef:
        """Async acquire while preserving the provider's own async hook."""
        key = self._thread_key(thread_id, user_id)
        async with self._hold_async_acquire(key) as group:
            if self._instance_leases and (failed := self._failed_scope_returns(key)):
                await run_sync_lifecycle_operation(self._settle_returns, failed)
            existing_ref = self._active_owner_binding(
                owner_id,
                key,
                release_on_last=release_on_last,
            )
            if existing_ref is not None and await can_reuse_cached_sandbox_async(self._provider, existing_ref):
                return existing_ref
            return await self._acquire_and_bind_async(
                owner_id,
                thread_id,
                user_id,
                key,
                group,
                release_on_last=release_on_last,
            )

    async def reuse_or_acquire_ref_async(
        self,
        owner_id: str,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
        release_on_last: bool = True,
        acquire_release_on_last: bool = True,
        allow_unscoped_borrow: bool = False,
    ) -> SandboxInstanceRef:
        """Async atomic retain-or-replace transition for a persisted sandbox."""
        key = self._thread_key(thread_id, user_id)
        async with self._hold_async_acquire(key) as group:
            if self._instance_leases and (failed := self._failed_scope_returns(key)):
                await run_sync_lifecycle_operation(self._settle_returns, failed)
            existing_ref = self._active_owner_binding(
                owner_id,
                key,
                release_on_last=release_on_last,
            )
            if existing_ref is not None and await can_reuse_cached_sandbox_async(self._provider, existing_ref):
                return existing_ref

            binding = None
            cached_ref = self._lookup_cached_instance(sandbox_id, key, allow_unscoped_borrow=allow_unscoped_borrow) if self._instance_leases else None
            if not self._instance_leases or (cached_ref is not None and await can_reuse_cached_sandbox_async(self._provider, cached_ref)):
                binding = self._bind_live_client(owner_id, cached_ref or sandbox_id, key, release_on_last=release_on_last, allow_unscoped_borrow=allow_unscoped_borrow)
            if binding is not None:
                ref, previous, release_previous = binding
                if release_previous and previous is not None:
                    await run_sync_lifecycle_operation(
                        self._release_if_idle,
                        previous.resource,
                        owner_id,
                    )
                return ref

            return await self._acquire_and_bind_async(
                owner_id,
                thread_id,
                user_id,
                key,
                group,
                release_on_last=acquire_release_on_last,
            )

    def cancel(self, owner_id: str, *, reset: bool = False) -> None:
        """Stop one execution while retaining its existing sandbox holder."""
        with self._metadata_lock:
            binding = self._bindings_by_owner.get(owner_id)
        if binding is None:
            return
        with self._serializer.hold(binding.thread_key):
            self._cancel_binding(owner_id, binding, reset)

    def _cancel_binding(self, owner_id: str, binding: _LeaseBinding, reset: bool) -> None:
        with self._metadata_lock:
            if self._bindings_by_owner.get(owner_id) is not binding:
                return
        sandbox = binding.resource.sandbox if isinstance(binding.resource, SandboxInstanceRef) else self._provider.get(binding.resource)
        if sandbox is None:
            raise SandboxNotFoundError("Sandbox unavailable during cancellation", sandbox_id=_resource_id(binding.resource))
        cancel = getattr(sandbox, "cancel_command_scope", None)
        if callable(cancel):
            cancel(owner_id)
        if reset:
            sandbox.release_command_scope(owner_id)

    async def cancel_async(self, owner_id: str, *, reset: bool = False) -> None:
        with self._metadata_lock:
            binding = self._bindings_by_owner.get(owner_id)
        if binding is not None:
            await _await_lease_cleanup(
                self._cancel_binding_async(owner_id, binding, reset),
                "Sandbox command cancellation failed while draining",
            )

    async def _cancel_binding_async(self, owner_id: str, binding: _LeaseBinding, reset: bool) -> None:
        async with self._serializer.hold_async_without_worker(binding.thread_key):
            await run_sync_lifecycle_operation(self._cancel_binding, owner_id, binding, reset, _executor=self._cleanup_executor)

    def _failed_returns(self, owner_id: str, expected_ref: SandboxInstanceRef | None) -> list[SandboxInstanceRef]:
        with self._metadata_lock:
            if expected_ref is not None:
                return [expected_ref] if self._return_failed(expected_ref) else []
            return [ref for refs in self._failed_by_scope.values() for ref in refs if self._instance_returns[ref].owner_id == owner_id]

    def release(self, owner_id: str, *, expected_ref: SandboxInstanceRef | None = None) -> None:
        """Release this execution and settle earlier failed returns of its exact clients."""
        try:
            self._settle_returns(self._failed_returns(owner_id, expected_ref))
        finally:
            with self._metadata_lock:
                binding = self._bindings_by_owner.get(owner_id)
            if binding is not None:
                with self._serializer.hold(binding.thread_key):
                    self._release_bound_owner(owner_id, binding.thread_key, expected_ref)

    def _release_bound_owner(self, owner_id: str, key: tuple[str, str], expected_ref: SandboxInstanceRef | None) -> None:
        """Release under the scope lock, rechecking the binding after the wait."""
        with self._metadata_lock:
            binding = self._bindings_by_owner.get(owner_id)
            if binding is None or binding.thread_key != key or expected_ref is not None and binding.resource != expected_ref:
                return
        try:
            sandbox = binding.resource.sandbox if isinstance(binding.resource, SandboxInstanceRef) else self._provider.get(binding.resource)
            if sandbox is not None:
                sandbox.release_command_scope(owner_id)
        finally:
            # Scope cleanup still uses the client: keep the holder until
            # it drains, then atomically decide whether parking is pending.
            with self._metadata_lock:
                binding, release_provider = self._remove_binding_locked(owner_id)
            if release_provider:
                assert binding is not None
                self._release_if_idle(binding.resource, owner_id)

    async def _release_async(self, owner_id: str, expected_ref: SandboxInstanceRef | None) -> None:
        try:
            if failed := self._failed_returns(owner_id, expected_ref):
                await run_sync_lifecycle_operation(self._settle_returns, failed, _executor=self._cleanup_executor)
        finally:
            with self._metadata_lock:
                binding = self._bindings_by_owner.get(owner_id)
            if binding is not None:
                async with self._serializer.hold_async_without_worker(binding.thread_key):
                    await run_sync_lifecycle_operation(self._release_bound_owner, owner_id, binding.thread_key, expected_ref, _executor=self._cleanup_executor)

    async def release_async(self, owner_id: str, *, expected_ref: SandboxInstanceRef | None = None) -> None:
        """Release a lease without blocking the caller's event loop."""
        await _await_lease_cleanup(
            self._release_async(owner_id, expected_ref),
            "Cancelled sandbox release failed during reconciliation",
        )

    def bound_instance(self, owner_id: str, sandbox_id: str) -> Sandbox | None:
        """Read the exact instance still held by this owner, including a retired generation."""
        with self._metadata_lock:
            binding = self._bindings_by_owner.get(owner_id)
            if binding is not None and isinstance(binding.resource, SandboxInstanceRef) and binding.resource.sandbox_id == sandbox_id:
                return binding.resource.sandbox
        return None

    def binding_for(self, owner_id: str) -> str | None:
        """Return the sandbox bound to an owner; intended for diagnostics/tests."""
        with self._metadata_lock:
            binding = self._bindings_by_owner.get(owner_id)
            return _resource_id(binding.resource) if binding is not None else None

    def is_borrowed_binding(self, owner_id: str) -> bool:
        """Return whether ``owner_id`` currently holds a non-releasing borrowed lease."""
        with self._metadata_lock:
            binding = self._bindings_by_owner.get(owner_id)
            return binding is not None and not binding.release_on_last

    def close(self) -> None:
        """Stop admission now, keeping cleanup available through the last acquire."""
        self._serializer.close()
        with self._metadata_lock:
            if self._closed:
                return
            self._closed = True
            shutdown = self._pending_async_acquires == 0
        if shutdown:
            self._cleanup_executor.shutdown(wait=False)


_manager_lock = threading.Lock()
_managers: dict[int, tuple[SandboxProvider, SandboxLeaseManager]] = {}


def get_sandbox_lease_manager(provider: SandboxProvider) -> SandboxLeaseManager:
    """Return the process-local lease manager for this provider object.

    Provider implementations are not required to be hashable, and distinct
    instances that compare equal must not share lifecycle state. Keep a strong
    identity entry until the provider is explicitly detached; the manager
    already owns the provider strongly, so a weak-key registry would not make
    the lifecycle shorter.
    """
    provider_id = id(provider)
    with _manager_lock:
        entry = _managers.get(provider_id)
        if entry is not None and entry[0] is provider:
            return entry[1]
        manager = SandboxLeaseManager(provider)
        _managers[provider_id] = (provider, manager)
        return manager


def discard_sandbox_lease_manager(provider: SandboxProvider) -> None:
    """Forget lease metadata when a provider singleton is detached."""
    provider_id = id(provider)
    with _manager_lock:
        entry = _managers.get(provider_id)
        if entry is None or entry[0] is not provider:
            manager = None
        else:
            _, manager = _managers.pop(provider_id)
    if manager is not None:
        manager.close()


def register_sandbox_prewarm_cleanup(context: dict[str, Any]) -> None:
    """Admit prewarm only inside an unconditional async lease-release finally."""
    context[SANDBOX_PREWARM_CLEANUP_CONTEXT_KEY] = _PREWARM_CLEANUP_MARKER
    ensure_sandbox_lease_owner(context)


def sandbox_prewarm_cleanup_registered(context: Any) -> bool:
    """Do not accept a serialized caller flag as an execution cleanup boundary."""
    return isinstance(context, dict) and context.get(SANDBOX_PREWARM_CLEANUP_CONTEXT_KEY) is _PREWARM_CLEANUP_MARKER


@dataclass(slots=True)
class _ExecutorWorker:
    lease: _ToolLease
    finished: Future[None] | None = None

    def run(self, function, *args):
        previous = getattr(_running_worker, "current", None)
        _running_worker.current = self
        try:
            return function(*args)
        finally:
            _running_worker.current = previous
            if self.finished is not None:
                self.finished.set_result(None)
                with self.lease.lock:
                    self.lease.workers.discard(self.finished)


# LangChain itself copies ContextVars inside the submitted callable. Use a
# thread-local for the lifetime of the work item enclosing that context.
_running_worker = threading.local()
_executor_lease: ContextVar[_ToolLease | None] = ContextVar("sandbox_executor_lease", default=None)


class _ExecutorSubmissions:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.submit = loop.run_in_executor
        self.previous_override = vars(loop).get("run_in_executor")
        self.users = 0

    def __call__(self, executor, func, *args):
        lease = _executor_lease.get()
        if lease is None or executor is not None and not isinstance(executor, ThreadPoolExecutor):
            return self.submit(executor, func, *args)
        return self.submit(executor, _ExecutorWorker(lease).run, func, *args)


@contextmanager
def _observe_executor(lease: _ToolLease) -> Iterator[None]:
    """Track the real worker boundary even when a tool overrides its async entry.

    Concurrent calls on the loop share one interceptor. ContextVars restrict
    it to this tool's submissions, and only workers that bind the lease count.
    """
    loop = asyncio.get_running_loop()
    observer = loop.run_in_executor
    if not isinstance(observer, _ExecutorSubmissions):
        observer = _ExecutorSubmissions(loop)
        loop.run_in_executor = observer
    observer.users += 1
    token = _executor_lease.set(lease)
    try:
        yield
    finally:
        _executor_lease.reset(token)
        observer.users -= 1
        if observer.users == 0 and loop.run_in_executor is observer:
            if observer.previous_override is None:
                del loop.run_in_executor
            else:
                loop.run_in_executor = observer.previous_override


@dataclass(slots=True)
class _ToolLease:
    runtime: object
    cleanup: ExitStack | AsyncExitStack | None
    owner: str = field(default_factory=lambda: f"tool:{uuid.uuid4()}")
    managers: set[SandboxLeaseManager] = field(default_factory=set)
    graph_owners: dict[SandboxLeaseManager, str] = field(default_factory=dict)
    shell_clients: set[SandboxInstanceRef] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)
    workers: set[Future[None]] = field(default_factory=set)

    def bind(self, provider: SandboxProvider) -> str:
        manager = get_sandbox_lease_manager(provider)
        with self.lock:
            if self.cleanup is None:
                raise SandboxRuntimeError("Sandbox tool call has already finished")
            if manager not in self.managers:
                if isinstance(self.cleanup, AsyncExitStack):
                    self.cleanup.push_async_callback(manager.release_async, self.owner)
                else:
                    self.cleanup.callback(manager.release, self.owner)
                self.managers.add(manager)
            worker = getattr(_running_worker, "current", None)
            if worker is not None and worker.lease is self and worker.finished is None:
                worker.finished = Future()
                self.workers.add(worker.finished)
        return self.owner

    def track_shell(self, sandbox: Sandbox) -> None:
        with self.lock:
            if self.cleanup is None:
                raise SandboxRuntimeError("Sandbox tool call has already finished")
            self.shell_clients.add(SandboxInstanceRef(sandbox.id, sandbox))

    def _cancel_worker(self) -> list[Future[None]]:
        with self.lock:
            # Fence a shell whose worker is still acquiring the client. A shell
            # admitted before this point observes the signal even if it has
            # not yet submitted its command.
            self.cleanup = None
            workers = list(self.workers)
        for ref in self.shell_clients:
            try:
                ref.sandbox.request_command_cancel(self.owner)
            except Exception:
                logger.warning("Could not signal cancelled sandbox command", exc_info=True)
        return workers

    async def drain_workers(self) -> None:
        workers = self._cancel_worker()
        if workers:
            await _drain_task_after_cancellation(asyncio.gather(*(asyncio.wrap_future(worker) for worker in workers)))

    async def run_tool[T](self, operation: Awaitable[T]) -> T:
        with _observe_executor(self):
            try:
                return await operation
            except asyncio.CancelledError:
                await self.drain_workers()
                raise


_tool_lease: ContextVar[_ToolLease | None] = ContextVar("sandbox_tool_lease", default=None)


@contextmanager
def _tool_lease_scope(runtime: Any, cleanup: ExitStack | AsyncExitStack) -> Iterator[_ToolLease | None]:
    """Give an ownerless ToolRuntime a lease bounded by its middleware invocation."""
    if runtime is None or isinstance(getattr(runtime, "context", None), MutableMapping):
        yield None
        return

    # Tool execution and outer result processing share one lifetime. A separate
    # tool call still owns its own scope, even on the same graph or thread.
    current = _tool_lease.get()
    if current is not None and current.runtime is runtime:
        yield current
        return

    lease = _ToolLease(runtime, cleanup)
    token = _tool_lease.set(lease)
    try:
        yield lease
    finally:
        with lease.lock:
            lease.cleanup = None
            if isinstance(cleanup, AsyncExitStack) and lease.workers:
                # A tool can handle cancellation and return successfully while
                # its executor worker is still running. Drain before releasing.
                cleanup.push_async_callback(lease.drain_workers)
        _tool_lease.reset(token)


@contextmanager
def sandbox_tool_lease_scope(runtime: Any) -> Iterator[None]:
    with ExitStack() as cleanup, _tool_lease_scope(runtime, cleanup):
        yield


@asynccontextmanager
async def sandbox_tool_lease_scope_async(runtime: Any) -> AsyncIterator[_ToolLease | None]:
    async with AsyncExitStack() as cleanup:
        with _tool_lease_scope(runtime, cleanup) as lease:
            yield lease


def instance_lease_owner(runtime: Any, provider: SandboxProvider) -> str | None:
    """Bind to the run when possible, otherwise to the tool that acquired the client."""
    lease = _tool_lease.get()
    if lease is not None and lease.runtime is runtime:
        return lease.bind(provider)
    return ensure_sandbox_lease_owner(runtime.context)


_graph_owners_lock = threading.Lock()
_graph_owners: WeakKeyDictionary[ExitStack | AsyncExitStack, dict[SandboxLeaseManager, str]] = WeakKeyDictionary()


def graph_instance_lease_owner(runtime: Any, manager: SandboxLeaseManager) -> str | None:
    """Hold an ownerless graph's client until its Pregel invocation exits."""
    lease = _tool_lease.get()
    if lease is None or lease.runtime is not runtime:
        return None
    # LangGraph 1.2.x (locked in backend/uv.lock) has no public graph-finalizer
    # hook for middleware. Its dispatcher schedules pushes on the owning
    # Pregel loop, whose stack also drains on interrupts and stream close.
    # Hand-invoked middleware has no such boundary and keeps its tool lease.
    config = getattr(runtime, "config", None) or {}
    dispatch = config.get("configurable", {}).get(CONFIG_KEY_CALL)
    schedule = getattr(dispatch, "keywords", {}).get("schedule_task")
    stack = getattr(getattr(schedule, "__self__", None), "stack", None)
    if not isinstance(stack, (ExitStack, AsyncExitStack)):
        return None

    with _graph_owners_lock:
        owners = _graph_owners.setdefault(stack, {})
        if manager not in owners:
            owner = owners[manager] = f"graph:{uuid.uuid4()}"
            # The graph's background executor must finish in-flight node work
            # before we close admission. Exit stacks unwind from the right;
            # adding to the left registers this after the framework's drains.
            if isinstance(stack, AsyncExitStack):
                cleanup = AsyncExitStack()
                cleanup.push_async_callback(manager.release_async, owner)
                stack._exit_callbacks.appendleft((False, cleanup.__aexit__))
            else:
                cleanup = ExitStack()
                cleanup.callback(manager.release, owner)
                stack._exit_callbacks.appendleft((True, cleanup.__exit__))
        lease.graph_owners[manager] = owners[manager]
        return owners[manager]


def sandbox_for_tool_result(runtime: Any, provider: SandboxProvider, sandbox_id: str) -> Sandbox | None:
    """Prefer the producing call's leased client over a same-ID replacement."""
    if not supports_instance_recovery(provider):
        return provider.get(sandbox_id)
    lease = _tool_lease.get()
    if lease is not None and lease.runtime is runtime and lease.managers:
        return get_sandbox_lease_manager(provider).bound_instance(lease.owner, sandbox_id)
    return None


def sandbox_tool_owner(runtime: Any, *, shell_client: Sandbox | None = None) -> str | None:
    """Read the admitted tool's owner for shell command execution and cancellation."""
    lease = _tool_lease.get()
    if lease is not None and lease.runtime is runtime and lease.managers:
        if shell_client is not None and getattr(shell_client, "supports_command_cancellation", False):
            lease.track_shell(shell_client)
        return lease.owner
    return sandbox_lease_owner(runtime.context)


def ensure_sandbox_lease_owner(context: Any) -> str | None:
    """Create one ephemeral owner id in a mutable runtime context."""
    if not isinstance(context, MutableMapping):
        return None
    existing = context.get(SANDBOX_LEASE_OWNER_CONTEXT_KEY)
    if isinstance(existing, str) and existing:
        return existing
    owner_id = f"agent:{uuid.uuid4()}"
    context[SANDBOX_LEASE_OWNER_CONTEXT_KEY] = owner_id
    return owner_id


def sandbox_lease_owner(context: Any) -> str | None:
    """Read an execution owner without creating one for direct tool callers."""
    if not isinstance(context, MutableMapping):
        return None
    owner_id = context.get(SANDBOX_LEASE_OWNER_CONTEXT_KEY)
    return owner_id if isinstance(owner_id, str) and owner_id else None


def sandbox_command_scope(context: Any) -> str | None:
    """Read the optional shell-session scope carried by subagent execution."""
    if not isinstance(context, dict):
        return None
    scope_id = context.get(SANDBOX_COMMAND_SCOPE_CONTEXT_KEY)
    return scope_id if isinstance(scope_id, str) and scope_id else None


def _sandbox_execution_lease(context: Any) -> tuple[str, str] | None:
    """Return a bound execution lease without initializing a provider."""
    owner_id = sandbox_lease_owner(context)
    if owner_id is None or not isinstance(context, MutableMapping):
        return None
    sandbox_id = context.get("sandbox_id")
    if not isinstance(sandbox_id, str) or not sandbox_id:
        return None
    return owner_id, sandbox_id


async def cancel_sandbox_execution_lease_async(context: Any, *, reset: bool = False) -> None:
    """Cancel only the currently bound execution; never initialize a sandbox."""
    lease = _sandbox_execution_lease(context)
    if lease is None:
        return
    from deerflow.sandbox.sandbox_provider import get_sandbox_provider

    owner_id, _sandbox_id = lease
    await get_sandbox_lease_manager(get_sandbox_provider()).cancel_async(owner_id, reset=reset)


def release_sandbox_execution_lease(context: Any) -> None:
    """Release a lead/embedded execution lease at its outer lifecycle fence."""
    lease = _sandbox_execution_lease(context)
    if lease is None:
        return

    # Import lazily so runs that never touch a sandbox do not initialize the
    # provider during terminal cleanup.
    from deerflow.sandbox.sandbox_provider import get_sandbox_provider

    owner_id, _sandbox_id = lease
    provider = get_sandbox_provider()
    get_sandbox_lease_manager(provider).release(owner_id)


async def release_sandbox_execution_lease_async(context: Any) -> None:
    """Drain speculative work before releasing the ordinary execution lease."""
    from deerflow.sandbox.prewarm import close_sandbox_prewarm_context

    if isinstance(context, dict):
        context.pop(SANDBOX_PREWARM_CLEANUP_CONTEXT_KEY, None)
    try:
        await close_sandbox_prewarm_context(context)
    finally:
        # Disabled/skipped speculation may own no lease while a later real tool
        # does. Its cleanup can re-raise cancellation after draining, or fail;
        # neither may bypass that ordinary execution's release. Do not return
        # from this finally: cancellation must survive even without a binding.
        lease = _sandbox_execution_lease(context)
        if lease is not None:
            from deerflow.sandbox.sandbox_provider import get_sandbox_provider

            owner_id, _sandbox_id = lease
            provider = get_sandbox_provider()
            await get_sandbox_lease_manager(provider).release_async(owner_id)
