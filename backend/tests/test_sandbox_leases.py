from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from deerflow.sandbox.exceptions import SandboxCapacityExceededError, SandboxNotFoundError
from deerflow.sandbox.lease import (
    SandboxClientUnavailableError,
    SandboxLeaseManager,
    acquire_sandbox_client_lease,
    discard_sandbox_lease_manager,
    get_sandbox_lease_manager,
)
from deerflow.sandbox.recovery import SandboxInstanceRef, SandboxRecoveryDrainRequired
from deerflow.sandbox.sandbox import Sandbox
from deerflow.sandbox.sandbox_provider import SandboxProvider
from deerflow.sandbox.search import GrepMatch


class _LeaseSandbox(Sandbox):
    def __init__(self, sandbox_id: str):
        super().__init__(sandbox_id)
        self.released_scopes: list[str] = []

    def execute_command(self, command, env=None, timeout=None):
        return command

    def release_command_scope(self, scope_id: str) -> None:
        self.released_scopes.append(scope_id)

    def read_file(self, path, start_line=None, end_line=None):
        return ""

    def download_file(self, path):
        return b""

    def list_dir(self, path, max_depth=2):
        return []

    def write_file(self, path, content, append=False):
        return None

    def glob(self, path, pattern, *, include_dirs=False, max_results=200):
        return [], False

    def grep(
        self,
        path: str,
        pattern: str,
        *,
        glob: str | None = None,
        literal: bool = False,
        case_sensitive: bool = False,
        max_results: int = 100,
    ) -> tuple[list[GrepMatch], bool]:
        return [], False

    def update_file(self, path, content):
        return None


class _LeaseProvider(SandboxProvider):
    def __init__(self):
        self.sandbox = _LeaseSandbox("shared")
        self.acquire_calls: list[tuple[str | None, str | None]] = []
        self.release_calls: list[str] = []

    def acquire(self, thread_id=None, *, user_id=None):
        self.acquire_calls.append((thread_id, user_id))
        return self.sandbox.id

    def get(self, sandbox_id):
        return self.sandbox if sandbox_id == self.sandbox.id else None

    def get_scoped(self, sandbox_id, *, thread_id, user_id):
        del thread_id, user_id
        return self.get(sandbox_id)

    def release(self, sandbox_id):
        self.release_calls.append(sandbox_id)


class _InstanceProvider(_LeaseProvider):
    supports_instance_recovery = True

    def __init__(self):
        super().__init__()
        self.released_refs = []

    def acquire_instance(self, thread_id=None, *, user_id=None):
        self.acquire_calls.append((thread_id, user_id))
        return SandboxInstanceRef(self.sandbox.id, self.sandbox)

    async def acquire_instance_async(self, thread_id=None, *, user_id=None):
        return self.acquire_instance(thread_id, user_id=user_id)

    def release_instance(self, ref):
        self.released_refs.append(ref)


def test_tool_result_keeps_the_producing_instance_when_its_id_is_reused() -> None:
    from deerflow.sandbox.lease import instance_lease_owner, sandbox_for_tool_result, sandbox_tool_lease_scope

    runtime = SimpleNamespace(context=None)
    provider = _InstanceProvider()
    manager = get_sandbox_lease_manager(provider)
    try:
        with sandbox_tool_lease_scope(runtime):
            owner = instance_lease_owner(runtime, provider)
            produced = manager.acquire_ref(owner, "thread", user_id="alice")
            provider.sandbox = _LeaseSandbox(produced.sandbox_id)
            assert sandbox_for_tool_result(runtime, provider, produced.sandbox_id) is produced.sandbox
        assert provider.released_refs == [produced]
        assert provider.get(produced.sandbox_id) is not produced.sandbox
    finally:
        discard_sandbox_lease_manager(provider)


@dataclass
class _UnhashableLeaseProvider(SandboxProvider):
    """Valid value-comparable provider whose instances are not hashable."""

    marker: str = "same"
    sandbox: _LeaseSandbox = field(default_factory=lambda: _LeaseSandbox("shared"), compare=False)
    release_calls: list[str] = field(default_factory=list, compare=False)

    def acquire(self, thread_id=None, *, user_id=None):
        return self.sandbox.id

    def get(self, sandbox_id):
        return self.sandbox if sandbox_id == self.sandbox.id else None

    def get_scoped(self, sandbox_id, *, thread_id, user_id):
        del thread_id, user_id
        return self.get(sandbox_id)

    def release(self, sandbox_id):
        self.release_calls.append(sandbox_id)


def test_manager_registry_supports_unhashable_provider() -> None:
    provider = _UnhashableLeaseProvider()
    assert provider.__hash__ is None

    try:
        manager = get_sandbox_lease_manager(provider)
        assert get_sandbox_lease_manager(provider) is manager
    finally:
        discard_sandbox_lease_manager(provider)


def test_manager_registry_distinguishes_equal_provider_instances_by_identity() -> None:
    first = _UnhashableLeaseProvider()
    second = _UnhashableLeaseProvider()
    assert first == second
    assert first is not second

    try:
        first_manager = get_sandbox_lease_manager(first)
        second_manager = get_sandbox_lease_manager(second)

        assert first_manager is not second_manager
        first_manager.retain("first-owner", "shared", thread_id="thread-1", user_id="user-1")
        second_manager.retain("second-owner", "shared", thread_id="thread-1", user_id="user-1")
        assert first_manager.binding_for("second-owner") is None
        assert second_manager.binding_for("first-owner") is None

        discard_sandbox_lease_manager(first)
        assert get_sandbox_lease_manager(second) is second_manager
    finally:
        discard_sandbox_lease_manager(first)
        discard_sandbox_lease_manager(second)


def test_last_execution_lease_is_the_only_provider_releaser() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)

    for owner_id in ("parent", "child-a", "child-b"):
        manager.retain(
            owner_id,
            "shared",
            thread_id="thread-1",
            user_id="user-1",
        )

    manager.release("child-a")
    manager.release("parent")
    assert provider.release_calls == []

    manager.release("child-b")
    assert provider.release_calls == ["shared"]
    assert provider.sandbox.released_scopes == ["child-a", "parent", "child-b"]


def test_idle_teardown_reservation_excludes_live_holders_and_fork_retention() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    try:
        manager.retain("parent", "shared", thread_id="parent-thread", user_id="user")
        with manager.reserve_idle_teardown("shared") as reserved:
            assert reserved is False
        manager.release("parent")

        with manager.reserve_idle_teardown("shared") as reserved:
            assert reserved is True
            with manager.reserve_idle_teardown("shared") as nested:
                assert nested is True
            errors: list[Exception] = []

            def retain_fork():
                try:
                    manager.retain("fork", "shared", thread_id="fork-thread", user_id="user", release_on_last=False)
                except Exception as error:
                    errors.append(error)

            borrower = threading.Thread(target=retain_fork)
            borrower.start()
            borrower.join(timeout=5)
            assert not borrower.is_alive()
            assert len(errors) == 1 and "teardown" in str(errors[0])
            assert manager.binding_for("fork") is None
        manager.retain("fork", "shared", thread_id="fork-thread", user_id="user", release_on_last=False)
        assert manager.binding_for("fork") == "shared"
    finally:
        manager.close()


def test_failed_rebind_to_teardown_keeps_the_previous_execution_binding() -> None:
    manager = SandboxLeaseManager(_LeaseProvider())
    try:
        manager.retain("owner", "previous", thread_id="thread", user_id="user")
        with manager.reserve_idle_teardown("shared") as reserved:
            assert reserved is True
            with pytest.raises(RuntimeError, match="teardown"):
                manager.retain("owner", "shared", thread_id="thread", user_id="user")
            assert manager.binding_for("owner") == "previous"
    finally:
        manager.close()


def test_execution_holder_survives_scope_cleanup_and_new_fork_defers_parking() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain("parent", "shared", thread_id="parent-thread", user_id="user")
    ordinary_cleanup = provider.sandbox.release_command_scope

    def cleanup(scope_id):
        if scope_id == "parent":
            assert manager.binding_for("parent") == "shared"
            with manager.reserve_idle_teardown("shared") as reserved:
                assert reserved is False
            manager.retain("fork", "shared", thread_id="fork-thread", user_id="user", release_on_last=False)
        ordinary_cleanup(scope_id)

    provider.sandbox.release_command_scope = cleanup
    try:
        manager.release("parent")
        assert provider.release_calls == []
        assert manager.binding_for("fork") == "shared"
        manager.release("fork")
        assert provider.release_calls == ["shared"]
        assert provider.sandbox.released_scopes == ["parent", "fork"]
    finally:
        manager.close()


@pytest.mark.parametrize("async_restore", [False, True], ids=["sync", "async"])
def test_late_fork_lookup_cannot_bind_a_client_after_parent_parks_it(async_restore) -> None:
    captured = threading.Event()
    resume = threading.Event()

    class ParkingProvider(_LeaseProvider):
        active = True

        def get(self, sandbox_id):
            client = super().get(sandbox_id) if self.active else None
            if threading.current_thread().name == "late-fork" and not captured.is_set():
                captured.set()
                assert resume.wait(timeout=5)
            return client

        def release(self, sandbox_id):
            super().release(sandbox_id)
            self.active = False

        def acquire(self, thread_id=None, *, user_id=None):
            self.sandbox = _LeaseSandbox("replacement")
            self.active = True
            return super().acquire(thread_id, user_id=user_id)

    provider = ParkingProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain("parent", "shared", thread_id="parent-thread", user_id="user")
    results: list[str] = []
    errors: list[BaseException] = []

    def restore_fork():
        try:
            options = dict(thread_id="fork-thread", user_id="user", release_on_last=False, allow_unscoped_borrow=True)
            result = asyncio.run(manager.reuse_or_acquire_async("fork", "shared", **options)) if async_restore else manager.reuse_or_acquire("fork", "shared", **options)
            results.append(result)
        except BaseException as error:
            errors.append(error)

    fork = threading.Thread(target=restore_fork, name="late-fork")
    fork.start()
    try:
        assert captured.wait(timeout=5)
        manager.release("parent")
        assert provider.release_calls == ["shared"]
        resume.set()
        fork.join(timeout=5)
        assert not fork.is_alive()
        assert errors == []
        assert results == ["replacement"]
        assert manager.binding_for("fork") == "replacement"
        assert provider.get("replacement") is provider.sandbox
        manager.release("fork")
        assert provider.release_calls == ["shared", "replacement"]
    finally:
        resume.set()
        fork.join(timeout=5)
        manager.close()


@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
def test_acquire_does_not_bind_a_client_that_disappeared_before_admission(async_acquire) -> None:
    class MissingClientProvider(_LeaseProvider):
        def get(self, sandbox_id):
            return None

    provider = MissingClientProvider()
    manager = SandboxLeaseManager(provider)
    try:
        with pytest.raises(SandboxNotFoundError, match="Sandbox not found after acquisition"):
            if async_acquire:
                asyncio.run(manager.acquire_async("owner", "thread", user_id="user"))
            else:
                manager.acquire("owner", "thread", user_id="user")
        assert manager.binding_for("owner") is None
        assert provider.release_calls == ["shared"]
    finally:
        manager.close()


def test_non_releasing_holder_defers_parent_release_until_its_scope_is_clean() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "parent",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
    )
    manager.retain(
        "fork-child",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
        release_on_last=False,
    )

    manager.release("parent")
    assert provider.release_calls == []

    manager.release("fork-child")

    assert provider.release_calls == ["shared"]
    assert provider.sandbox.released_scopes == ["parent", "fork-child"]


def test_lone_non_releasing_holder_does_not_park_warm_sandbox() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "upload",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
        release_on_last=False,
    )

    manager.release("upload")

    assert provider.release_calls == []
    assert provider.sandbox.released_scopes == ["upload"]


def test_normal_acquire_upgrades_existing_non_releasing_holder() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "child",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
        release_on_last=False,
    )

    sandbox_id = manager.acquire("child", "thread-1", user_id="user-1")
    manager.release("child")

    assert sandbox_id == "shared"
    assert provider.acquire_calls == []
    assert provider.release_calls == ["shared"]


def test_release_is_idempotent_for_executor_finally_safety_net() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "child",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
    )

    manager.release("child")
    manager.release("child")

    assert provider.release_calls == ["shared"]
    assert provider.sandbox.released_scopes == ["child"]


def test_repeated_acquire_for_same_owner_does_not_reacquire_provider() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)

    first = manager.acquire("child", "thread-1", user_id="user-1")
    second = manager.acquire("child", "thread-1", user_id="user-1")

    assert first == second == "shared"
    assert provider.acquire_calls == [("thread-1", "user-1")]


class _BlockingLookupProvider(_LeaseProvider):
    def __init__(self) -> None:
        super().__init__()
        self.lookup_started = threading.Event()
        self.allow_lookup = threading.Event()
        self._block_next_lookup = False
        self._lookup_control = threading.Lock()

    def arm_lookup(self) -> None:
        with self._lookup_control:
            self._block_next_lookup = True

    def get(self, sandbox_id):
        with self._lookup_control:
            block_lookup = self._block_next_lookup
            self._block_next_lookup = False
        if block_lookup:
            self.lookup_started.set()
            assert self.allow_lookup.wait(timeout=10)
        return super().get(sandbox_id)


def test_reuse_lookup_and_retain_block_last_owner_release_as_one_transition() -> None:
    provider = _BlockingLookupProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "previous",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
    )
    provider.arm_lookup()

    reused_ids: list[str] = []
    reuse = manager.reuse_or_acquire
    reuse_thread = threading.Thread(
        target=lambda: reused_ids.append(
            reuse(
                "next",
                "shared",
                thread_id="thread-1",
                user_id="user-1",
            )
        )
    )
    release_thread = threading.Thread(target=manager.release, args=("previous",))

    reuse_thread.start()
    assert provider.lookup_started.wait(timeout=10)
    release_thread.start()
    release_thread.join(timeout=0.05)
    assert release_thread.is_alive()

    provider.allow_lookup.set()
    reuse_thread.join(timeout=1)
    release_thread.join(timeout=1)

    assert not reuse_thread.is_alive()
    assert not release_thread.is_alive()
    assert reused_ids == ["shared"]
    assert manager.binding_for("next") == "shared"
    assert provider.release_calls == []


def test_async_reuse_lookup_and_retain_block_last_owner_release_as_one_transition() -> None:
    provider = _BlockingLookupProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "previous",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
    )
    provider.arm_lookup()

    reused_ids: list[str] = []
    reuse_async = manager.reuse_or_acquire_async

    def run_async_reuse() -> None:
        reused_ids.append(
            asyncio.run(
                reuse_async(
                    "next",
                    "shared",
                    thread_id="thread-1",
                    user_id="user-1",
                )
            )
        )

    reuse_thread = threading.Thread(target=run_async_reuse)
    release_thread = threading.Thread(target=manager.release, args=("previous",))

    reuse_thread.start()
    assert provider.lookup_started.wait(timeout=10)
    release_thread.start()
    release_thread.join(timeout=0.05)
    assert release_thread.is_alive()

    provider.allow_lookup.set()
    reuse_thread.join(timeout=1)
    release_thread.join(timeout=1)

    assert not reuse_thread.is_alive()
    assert not release_thread.is_alive()
    assert reused_ids == ["shared"]
    assert manager.binding_for("next") == "shared"
    assert provider.release_calls == []


def test_reuse_acquires_fresh_sandbox_for_stale_owner_binding() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "next",
        "stale",
        thread_id="thread-1",
        user_id="user-1",
    )

    sandbox_id = manager.reuse_or_acquire(
        "next",
        "stale",
        thread_id="thread-1",
        user_id="user-1",
    )

    assert sandbox_id == "shared"
    assert manager.binding_for("next") == "shared"
    assert provider.acquire_calls == [("thread-1", "user-1")]


@pytest.mark.anyio
async def test_async_reuse_acquires_fresh_sandbox_for_stale_owner_binding() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "next",
        "stale",
        thread_id="thread-1",
        user_id="user-1",
    )

    sandbox_id = await manager.reuse_or_acquire_async(
        "next",
        "stale",
        thread_id="thread-1",
        user_id="user-1",
    )

    assert sandbox_id == "shared"
    assert manager.binding_for("next") == "shared"
    assert provider.acquire_calls == [("thread-1", "user-1")]


@pytest.mark.anyio
async def test_async_lazy_acquires_share_one_release_boundary() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)

    assert await asyncio.gather(
        manager.acquire_async("child-a", "thread-1", user_id="user-1"),
        manager.acquire_async("child-b", "thread-1", user_id="user-1"),
    ) == ["shared", "shared"]

    await manager.release_async("child-a")
    assert provider.release_calls == []
    await manager.release_async("child-b")
    assert provider.release_calls == ["shared"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("sibling_owner", "reuse", "cancel_first"),
    [("owner", False, False), ("sibling", True, False), ("sibling", False, True)],
)
async def test_overlapping_async_acquires_share_capacity_failure_and_allow_retry(sibling_owner, reuse, cancel_first) -> None:
    acquire_started = asyncio.Event()
    allow_failure = asyncio.Event()
    sibling_entered = asyncio.Event()

    class CapacityProvider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            sandbox_id = self.acquire(thread_id, user_id=user_id)
            if len(self.acquire_calls) == 1:
                acquire_started.set()
                await allow_failure.wait()
                raise SandboxCapacityExceededError(active=2, replicas=2, retry_after_seconds=7)
            return sandbox_id

    provider = CapacityProvider()
    manager = SandboxLeaseManager(provider)

    async def acquire_sibling():
        sibling_entered.set()
        if reuse:
            return await manager.reuse_or_acquire_ref_async(sibling_owner, "expired", thread_id="thread-1", user_id="user-1")
        return await manager.acquire_ref_async(sibling_owner, "thread-1", user_id="user-1")

    first = asyncio.create_task(manager.acquire_ref_async("owner", "thread-1", user_id="user-1"))
    tasks = [first]
    try:
        await acquire_started.wait()
        tasks.append(asyncio.create_task(acquire_sibling()))
        await sibling_entered.wait()
        if cancel_first:
            first.cancel()
        allow_failure.set()
        failure, sibling_result = await asyncio.gather(*tasks, return_exceptions=True)

        assert isinstance(failure, asyncio.CancelledError if cancel_first else SandboxCapacityExceededError)
        assert isinstance(sibling_result, SandboxCapacityExceededError)
        assert sibling_result.details["active"] == 2
        assert sibling_result.details["replicas"] == 2
        assert sibling_result.details["retry_after_seconds"] == 7
        if not cancel_first:
            assert sibling_result.details == failure.details
            assert sibling_result is not failure
        assert provider.acquire_calls == [("thread-1", "user-1")]
        assert manager.binding_for("owner") is None
        assert manager.binding_for(sibling_owner) is None

        ref = await manager.acquire_ref_async("owner", "thread-1", user_id="user-1")
        assert ref.sandbox is provider.sandbox
        assert provider.acquire_calls == [("thread-1", "user-1")] * 2
        await manager.release_async("owner")
        assert provider.release_calls == ["shared"]
    finally:
        allow_failure.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        manager.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("reason", "shares_failure", "opaque_details"),
    [
        ("capacity", True, False),
        ("capacity_backend", True, False),
        ("capacity_initializing", True, False),
        ("shutdown", False, False),
        ("provider_specific", False, False),
        pytest.param(None, False, False, id="runtime-error"),
        pytest.param("capacity", False, True, id="opaque-diagnostics"),
    ],
)
async def test_async_capacity_failure_only_applies_to_already_waiting_acquires(reason, shares_failure, opaque_details) -> None:
    acquire_started = asyncio.Event()
    allow_failure = asyncio.Event()
    reuse_started = asyncio.Event()
    allow_reuse_check = asyncio.Event()
    older_entered = asyncio.Event()
    peer_entered = asyncio.Event()
    later_entered = asyncio.Event()

    class ProviderCapacityError(SandboxCapacityExceededError):
        def __init__(self, *, pool):
            super().__init__(
                f"{pool} unavailable",
                active=2,
                warm=1,
                reserved=3,
                transitioning=4,
                replicas=10,
                reason=reason,
                retry_after_seconds=7,
            )
            self.details["pool"] = {"labels": [pool]}
            if opaque_details:
                self.details["diagnostic"] = threading.Lock()

    failure = RuntimeError("test-pool unavailable") if reason is None else ProviderCapacityError(pool="test-pool")

    class CapacityProvider(_InstanceProvider):
        async def acquire_instance_async(self, thread_id=None, *, user_id=None):
            ref = self.acquire_instance(thread_id, user_id=user_id)
            if len(self.acquire_calls) == 1:
                acquire_started.set()
                await allow_failure.wait()
                raise failure
            return ref

        async def check_cached_sandbox_async(self, ref):
            reuse_started.set()
            await allow_reuse_check.wait()
            return False

    provider = CapacityProvider()
    manager = SandboxLeaseManager(provider)

    async def older_acquire():
        older_entered.set()
        return await manager.reuse_or_acquire_ref_async("older", "shared", thread_id="thread-1", user_id="user-1")

    async def acquire_owner(owner, entered):
        entered.set()
        return await manager.acquire_ref_async(owner, "thread-1", user_id="user-1")

    first = asyncio.create_task(manager.acquire_ref_async("first", "thread-1", user_id="user-1"))
    tasks = [first]
    try:
        await acquire_started.wait()
        older = asyncio.create_task(older_acquire())
        tasks.append(older)
        await older_entered.wait()
        peer = asyncio.create_task(acquire_owner("peer", peer_entered))
        tasks.append(peer)
        await peer_entered.wait()
        allow_failure.set()

        with pytest.raises(type(failure), match="test-pool unavailable") as caught:
            await first
        assert caught.value is failure
        assert manager.binding_for("first") is None
        if reason is not None:
            caught.value.details.pop("retry_after_seconds")
            caught.value.details["pool"]["labels"].append("changed by first caller")

        await reuse_started.wait()
        later = asyncio.create_task(acquire_owner("later", later_entered))
        tasks.append(later)
        await later_entered.wait()
        allow_reuse_check.set()

        previous_error = failure
        for waiter, owner in ((older, "older"), (peer, "peer")):
            if shares_failure:
                with pytest.raises(SandboxCapacityExceededError, match="test-pool unavailable") as sibling:
                    await waiter
                error = sibling.value
                assert type(error) is SandboxCapacityExceededError
                assert error is not previous_error
                previous_error = error
                assert error.message == "test-pool unavailable"
                assert error.reason == reason
                assert error.retry_after_seconds == 7
                assert (error.active, error.warm, error.reserved, error.transitioning, error.replicas) == (2, 1, 3, 4, 10)
                assert error.details == {
                    "code": "SANDBOX_CAPACITY_EXCEEDED",
                    "reason": reason,
                    "retryable": True,
                    "retry_after_seconds": 7,
                    "active": 2,
                    "warm": 1,
                    "reserved": 3,
                    "transitioning": 4,
                    "replicas": 10,
                    "pool": {"labels": ["test-pool"]},
                }
                error.details["pool"]["labels"].append("changed by waiter")
                assert manager.binding_for(owner) is None
            else:
                assert (await waiter).sandbox is provider.sandbox
                assert manager.binding_for(owner) == "shared"

        ref = await later
        assert ref.sandbox is provider.sandbox
        assert provider.acquire_calls == [("thread-1", "user-1")] * (2 if shares_failure else 4)
        await manager.release_async("older")
        await manager.release_async("peer")
        assert provider.released_refs == []
        await manager.release_async("later")
        assert provider.released_refs == [ref]
    finally:
        allow_failure.set()
        allow_reuse_check.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        manager.close()


@pytest.mark.anyio
async def test_snapshot_replay_failure_does_not_detach_later_group() -> None:
    first_started = asyncio.Event()
    fail_first = asyncio.Event()
    older_entered = asyncio.Event()
    reuse_started = asyncio.Event()
    finish_reuse = asyncio.Event()
    later_entered = asyncio.Event()
    later_started = asyncio.Event()
    fail_later = asyncio.Event()
    peer_entered = asyncio.Event()

    class DiagnosticWithOpaqueCopy:
        def __deepcopy__(self, memo):
            return threading.Lock()

    class CapacityProvider(_InstanceProvider):
        async def acquire_instance_async(self, thread_id=None, *, user_id=None):
            ref = self.acquire_instance(thread_id, user_id=user_id)
            attempt = len(self.acquire_calls)
            if attempt == 1:
                first_started.set()
                await fail_first.wait()
                error = SandboxCapacityExceededError("initial capacity failure")
                error.details["diagnostic"] = DiagnosticWithOpaqueCopy()
                raise error
            if attempt == 2:
                raise SandboxCapacityExceededError("older caller's independent retry failed")
            if attempt == 3:
                later_started.set()
                await fail_later.wait()
                raise SandboxCapacityExceededError("later group capacity failure")
            return ref

        async def check_cached_sandbox_async(self, ref):
            reuse_started.set()
            await finish_reuse.wait()
            return False

    provider = CapacityProvider()
    manager = SandboxLeaseManager(provider)

    async def acquire(owner, entered):
        entered.set()
        return await manager.acquire_ref_async(owner, "thread-1", user_id="user-1")

    async def reuse():
        older_entered.set()
        return await manager.reuse_or_acquire_ref_async("older", "shared", thread_id="thread-1", user_id="user-1")

    first = asyncio.create_task(manager.acquire_ref_async("first", "thread-1", user_id="user-1"))
    tasks = [first]
    try:
        await first_started.wait()
        older = asyncio.create_task(reuse())
        tasks.append(older)
        await older_entered.wait()
        fail_first.set()
        with pytest.raises(SandboxCapacityExceededError, match="initial capacity failure"):
            await first

        await reuse_started.wait()
        later = asyncio.create_task(acquire("later", later_entered))
        tasks.append(later)
        await later_entered.wait()
        finish_reuse.set()
        with pytest.raises(SandboxCapacityExceededError, match="independent retry failed"):
            await older

        await later_started.wait()
        peer = asyncio.create_task(acquire("peer", peer_entered))
        tasks.append(peer)
        await peer_entered.wait()
        fail_later.set()
        with pytest.raises(SandboxCapacityExceededError, match="later group capacity failure") as lead:
            await later
        with pytest.raises(SandboxCapacityExceededError, match="later group capacity failure") as waiting:
            await peer
        assert waiting.value is not lead.value
        assert provider.acquire_calls == [("thread-1", "user-1")] * 3
        assert all(manager.binding_for(owner) is None for owner in ("first", "older", "later", "peer"))

        ref = await manager.acquire_ref_async("retry", "thread-1", user_id="user-1")
        assert ref.sandbox is provider.sandbox
        assert provider.acquire_calls == [("thread-1", "user-1")] * 4
        await manager.release_async("retry")
        assert provider.released_refs == [ref]
    finally:
        fail_first.set()
        finish_reuse.set()
        fail_later.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        manager.close()


@pytest.mark.anyio
async def test_cancelled_waiter_does_not_cancel_other_owners_acquire() -> None:
    acquire_started = asyncio.Event()
    allow_acquire = asyncio.Event()
    waiter_entered = asyncio.Event()

    class PendingProvider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            acquire_started.set()
            await allow_acquire.wait()
            return self.acquire(thread_id, user_id=user_id)

    provider = PendingProvider()
    manager = SandboxLeaseManager(provider)

    async def acquire_waiter():
        waiter_entered.set()
        return await manager.acquire_ref_async("waiter", "thread-1", user_id="user-1")

    first = asyncio.create_task(manager.acquire_ref_async("owner", "thread-1", user_id="user-1"))
    tasks = [first]
    try:
        await acquire_started.wait()
        waiter = asyncio.create_task(acquire_waiter())
        tasks.append(waiter)
        await waiter_entered.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

        allow_acquire.set()
        assert (await first).sandbox is provider.sandbox
        assert manager.binding_for("waiter") is None
        assert provider.acquire_calls == [("thread-1", "user-1")]
        await manager.release_async("owner")
        assert provider.release_calls == ["shared"]
    finally:
        allow_acquire.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        manager.close()


@pytest.mark.anyio
async def test_repeated_async_acquire_for_same_owner_does_not_reacquire_provider() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)

    first = await manager.acquire_async("child", "thread-1", user_id="user-1")
    second = await manager.acquire_async("child", "thread-1", user_id="user-1")

    assert first == second == "shared"
    assert provider.acquire_calls == [("thread-1", "user-1")]


@pytest.fixture
def deferred_skill_runtime(monkeypatch):
    from deerflow.config.paths import SkillSandboxScope
    from deerflow.sandbox import skill_view as skill_view_mod
    from deerflow.sandbox import tools
    from deerflow.sandbox.identity import SKILL_SANDBOX_SCOPE_KEY
    from deerflow.sandbox.lease import ensure_sandbox_lease_owner
    from deerflow.sandbox.skill_view import DEFERRED_SKILL_VIEW_KEY, DeferredSkillView

    provider = _LeaseProvider()
    monkeypatch.setattr(provider, "uses_thread_data_mounts", True)
    monkeypatch.setattr(provider, "supports_agent_skill_isolation", True)
    monkeypatch.setattr(tools, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(skill_view_mod, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(skill_view_mod, "get_initialized_sandbox_provider", lambda: provider)
    scope = SkillSandboxScope("thread-1", {"specialist"})
    context = {"thread_id": "thread-1", SKILL_SANDBOX_SCOPE_KEY: scope}
    owner_id = ensure_sandbox_lease_owner(context)
    view = DeferredSkillView(scope, "user-1", owner_id, object)
    context[DEFERRED_SKILL_VIEW_KEY] = view
    runtime = SimpleNamespace(context=context, config={}, state={})
    monkeypatch.setattr(tools, "resolve_runtime_user_id", lambda _: "user-1")
    manager = get_sandbox_lease_manager(provider)
    try:
        with tools.sandbox_authorization_scope(runtime):
            yield tools, provider, manager, runtime, owner_id
    finally:
        manager.release(owner_id)
        discard_sandbox_lease_manager(provider)


@pytest.mark.anyio
@pytest.mark.parametrize("async_tools", [False, True])
async def test_failed_deferred_skill_sync_releases_lease_and_can_retry(deferred_skill_runtime, monkeypatch, async_tools) -> None:
    tools, provider, manager, runtime, owner_id = deferred_skill_runtime

    def fail_upload(*args, **kwargs):
        raise OSError("skill upload failed")

    async def initialize():
        if async_tools:
            return await tools.ensure_sandbox_initialized_async(runtime)
        return tools.ensure_sandbox_initialized(runtime)

    with monkeypatch.context() as patch:
        patch.setattr(provider, "sync_agent_skills", fail_upload)
        with pytest.raises(OSError, match="skill upload failed"):
            await initialize()
    assert manager.binding_for(owner_id) is None
    assert "sandbox_id" not in runtime.context
    assert "sandbox" not in runtime.state
    assert provider.release_calls == ["shared"]

    assert await initialize() is provider.sandbox
    assert manager.binding_for(owner_id) == "shared"


@pytest.mark.anyio
async def test_cancelled_deferred_skill_sync_does_not_release_a_waiting_tools_lease(deferred_skill_runtime, monkeypatch) -> None:
    tools, provider, manager, runtime, owner_id = deferred_skill_runtime
    loop = asyncio.get_running_loop()
    syncing = asyncio.Event()
    finish_sync = threading.Event()
    uploads = 0

    def upload(*args, **kwargs):
        nonlocal uploads
        uploads += 1
        if uploads == 1:
            loop.call_soon_threadsafe(syncing.set)
            assert finish_sync.wait(5)

    monkeypatch.setattr(provider, "sync_agent_skills", upload)
    first = asyncio.create_task(tools.ensure_sandbox_initialized_async(runtime))
    second = None
    try:
        await asyncio.wait_for(syncing.wait(), 5)
        first.cancel()
        second = asyncio.create_task(tools.ensure_sandbox_initialized_async(runtime))
        await asyncio.sleep(0)
        assert manager.binding_for(owner_id) == "shared"
        finish_sync.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await asyncio.wait_for(second, 5) is provider.sandbox
        with monkeypatch.context() as patch:
            from deerflow.sandbox import skill_view as skill_view_mod

            def unexpected_lifecycle_call(*args, **kwargs):
                pytest.fail("A bound skill sandbox should bypass initialization")

            patch.setattr(skill_view_mod, "run_sync_lifecycle_operation", unexpected_lifecycle_call)
            patch.setattr(manager, "acquire_async", unexpected_lifecycle_call)
            assert await tools.ensure_sandbox_initialized_async(runtime) is provider.sandbox
        assert uploads == 2
        assert provider.release_calls == ["shared"]
        assert manager.binding_for(owner_id) == "shared"
    finally:
        finish_sync.set()
        if second is not None:
            await asyncio.gather(first, second, return_exceptions=True)
        else:
            await asyncio.gather(first, return_exceptions=True)


@pytest.mark.anyio
async def test_cancelled_async_acquire_releases_unbound_provider_result() -> None:
    acquire_started = asyncio.Event()
    allow_acquire = asyncio.Event()

    class _BlockingAsyncProvider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            self.acquire_calls.append((thread_id, user_id))
            acquire_started.set()
            await allow_acquire.wait()
            return self.sandbox.id

    provider = _BlockingAsyncProvider()
    manager = SandboxLeaseManager(provider)
    acquire_task = asyncio.create_task(manager.acquire_async("child", "thread-1", user_id="user-1"))
    await acquire_started.wait()

    acquire_task.cancel()
    await asyncio.sleep(0)
    assert not acquire_task.done()

    allow_acquire.set()
    with pytest.raises(asyncio.CancelledError):
        await acquire_task

    assert manager.binding_for("child") is None
    assert provider.release_calls == ["shared"]


@pytest.mark.anyio
@pytest.mark.parametrize("cancel", [True, False], ids=["cancelled", "missing-client"])
async def test_acquire_rollback_completes_while_a_writer_waits_for_the_same_scope(cancel, monkeypatch):
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    started = asyncio.Event()
    finish = asyncio.Event()
    writer_started = asyncio.Event()
    spare = threading.Event()

    class Provider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            started.set()
            await finish.wait()
            return self.sandbox.id if cancel else "missing"

    provider = Provider()
    manager = SandboxLeaseManager(provider)

    def write_check():
        # The synchronous lookup performed by the read-before-write gate.
        loop.call_soon_threadsafe(writer_started.set)
        return manager.acquire_ref("writer", "t", user_id="u")

    with ThreadPoolExecutor(max_workers=2) as pool:
        monkeypatch.setattr(loop, "run_in_executor", lambda executor, fn, *args: submit(pool if executor is None else executor, fn, *args))
        # Keep one spare worker for teardown so a regression cannot hang pytest.
        rescue = submit(pool, spare.wait)
        acquire = asyncio.create_task(manager.acquire_async("child", "t", user_id="u"))
        writer = None
        try:
            await asyncio.wait_for(started.wait(), 5)
            writer = asyncio.create_task(asyncio.to_thread(write_check))
            await asyncio.wait_for(writer_started.wait(), 5)
            if cancel:
                acquire.cancel()
            finish.set()

            _, pending = await asyncio.wait([acquire, writer], timeout=5)
            assert not pending, "rollback must make progress while the writer waits for the scope lock"
            with pytest.raises(asyncio.CancelledError if cancel else SandboxClientUnavailableError):
                await acquire
            assert (await writer).sandbox is provider.sandbox
            assert manager.binding_for("child") is None
            assert provider.release_calls == [provider.sandbox.id if cancel else "missing"]
        finally:
            spare.set()
            finish.set()
            await asyncio.gather(acquire, rescue, return_exceptions=True)
            if writer is not None:
                await asyncio.gather(writer, return_exceptions=True)
            manager.release("writer")
            manager.close()


@pytest.mark.anyio
async def test_provider_replacement_keeps_rollback_available_until_the_last_acquire(monkeypatch):
    from deerflow.sandbox import sandbox_provider
    from deerflow.sandbox.acquire_serialization import AcquireSerializerClosed

    started = asyncio.Event()
    finish_cancelled = asyncio.Event()
    finish_missing = asyncio.Event()

    class Provider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            self.acquire_calls.append((thread_id, user_id))
            if len(self.acquire_calls) == 2:
                started.set()
            if thread_id == "first":
                await finish_cancelled.wait()
                return self.sandbox.id
            if thread_id == "second":
                await finish_missing.wait()
            return "missing"

    old = Provider()
    replacement = _LeaseProvider()
    monkeypatch.setattr(sandbox_provider, "_default_sandbox_provider", old)
    monkeypatch.setattr(sandbox_provider, "_default_sandbox_factory_path", None)
    manager = get_sandbox_lease_manager(old)
    first = asyncio.create_task(manager.acquire_async("a", "first", user_id="u"))
    second = asyncio.create_task(manager.reuse_or_acquire_async("b", "stale", thread_id="second", user_id="u"))
    try:
        await asyncio.wait_for(started.wait(), 5)
        sandbox_provider.set_sandbox_provider(replacement)
        with pytest.raises(AcquireSerializerClosed):
            await manager.acquire_async("late", "third", user_id="u")

        first.cancel()
        finish_cancelled.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        finish_missing.set()
        with pytest.raises(SandboxClientUnavailableError):
            await second
        assert old.release_calls == ["shared", "missing"]
        assert replacement.release_calls == []
        with pytest.raises(RuntimeError, match="shutdown"):
            manager._cleanup_executor.submit(lambda: None)
    finally:
        finish_cancelled.set()
        finish_missing.set()
        await asyncio.gather(first, second, return_exceptions=True)
        discard_sandbox_lease_manager(old)


@pytest.mark.anyio
async def test_cancelled_acquire_defers_rollback_until_a_fork_borrower_drains() -> None:
    started = asyncio.Event()
    finish = asyncio.Event()

    class BlockingProvider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            started.set()
            await finish.wait()
            return self.sandbox.id

    provider = BlockingProvider()
    manager = SandboxLeaseManager(provider)
    task = asyncio.create_task(manager.acquire_async("cancelled", "parent-thread", user_id="user"))
    try:
        await started.wait()
        manager.retain("fork", "shared", thread_id="fork-thread", user_id="user", release_on_last=False)
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert provider.release_calls == []
        await manager.release_async("fork")
        assert provider.release_calls == ["shared"]
        assert provider.sandbox.released_scopes == ["fork"]
    finally:
        finish.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        manager.close()


@pytest.mark.anyio
async def test_repeated_cancellation_waits_for_provider_acquire_reconciliation() -> None:
    acquire_started = asyncio.Event()
    allow_acquire = asyncio.Event()

    class _BlockingAsyncProvider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            self.acquire_calls.append((thread_id, user_id))
            acquire_started.set()
            await allow_acquire.wait()
            return self.sandbox.id

    provider = _BlockingAsyncProvider()
    manager = SandboxLeaseManager(provider)
    acquire_task = asyncio.create_task(manager.acquire_async("cancelled", "thread-1", user_id="user-1"))
    await acquire_started.wait()

    acquire_task.cancel()
    await asyncio.sleep(0)
    acquire_task.cancel()
    await asyncio.sleep(0)

    retain_done = threading.Event()

    def retain_next_owner() -> None:
        manager.retain(
            "next",
            "shared",
            thread_id="thread-1",
            user_id="user-1",
        )
        retain_done.set()

    retain_thread = threading.Thread(target=retain_next_owner)
    retain_thread.start()
    try:
        assert not acquire_task.done()
        retain_thread.join(timeout=0.05)
        assert retain_thread.is_alive()

        allow_acquire.set()
        with pytest.raises(asyncio.CancelledError):
            await acquire_task
        retain_thread.join(timeout=1)

        assert not retain_thread.is_alive()
        assert retain_done.is_set()
        assert provider.release_calls == ["shared"]
        assert manager.binding_for("cancelled") is None
        assert manager.binding_for("next") == "shared"
    finally:
        allow_acquire.set()
        retain_thread.join(timeout=1)
        manager.close()


@pytest.mark.anyio
async def test_cancelled_async_acquire_keeps_same_thread_serialized_through_reconciliation() -> None:
    acquire_started = asyncio.Event()
    allow_acquire = asyncio.Event()
    release_started = threading.Event()
    allow_release = threading.Event()

    class _BlockingReconciliationProvider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            self.acquire_calls.append((thread_id, user_id))
            acquire_started.set()
            await allow_acquire.wait()
            return self.sandbox.id

        def release(self, sandbox_id):
            release_started.set()
            allow_release.wait(timeout=1)
            super().release(sandbox_id)

    provider = _BlockingReconciliationProvider()
    manager = SandboxLeaseManager(provider)
    acquire_task = asyncio.create_task(manager.acquire_async("cancelled", "thread-1", user_id="user-1"))
    await acquire_started.wait()

    acquire_task.cancel()
    allow_acquire.set()
    assert await asyncio.to_thread(release_started.wait, 10)
    acquire_task.cancel()
    await asyncio.sleep(0)
    assert not acquire_task.done()

    retain_done = threading.Event()

    def retain_next_owner() -> None:
        manager.retain(
            "next",
            "shared",
            thread_id="thread-1",
            user_id="user-1",
        )
        retain_done.set()

    retain_thread = threading.Thread(target=retain_next_owner)
    retain_thread.start()
    retain_thread.join(timeout=0.05)
    assert retain_thread.is_alive()

    allow_release.set()
    with pytest.raises(asyncio.CancelledError):
        await acquire_task
    retain_thread.join(timeout=1)

    assert not retain_thread.is_alive()
    assert retain_done.is_set()
    assert provider.release_calls == ["shared"]
    assert manager.binding_for("cancelled") is None
    assert manager.binding_for("next") == "shared"


@pytest.mark.anyio
async def test_cancelled_async_acquire_logs_reconciliation_failure(caplog) -> None:
    acquire_started = asyncio.Event()
    allow_acquire_failure = asyncio.Event()

    class _FailingCancelledAcquireProvider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            self.acquire_calls.append((thread_id, user_id))
            acquire_started.set()
            await allow_acquire_failure.wait()
            raise RuntimeError("provider acquire failed")

    provider = _FailingCancelledAcquireProvider()
    manager = SandboxLeaseManager(provider)
    acquire_task = asyncio.create_task(manager.acquire_async("cancelled", "thread-1", user_id="user-1"))
    await acquire_started.wait()

    with caplog.at_level("WARNING", logger="deerflow.sandbox.lease"):
        acquire_task.cancel()
        allow_acquire_failure.set()
        with pytest.raises(asyncio.CancelledError):
            await acquire_task

    assert "Cancelled sandbox acquire failed during reconciliation" in caplog.text
    assert "provider acquire failed" in caplog.text


@pytest.mark.anyio
async def test_cancelled_async_acquire_preserves_cancellation_when_rollback_fails(caplog) -> None:
    acquire_started = asyncio.Event()
    allow_acquire = asyncio.Event()

    class _FailingRollbackProvider(_LeaseProvider):
        async def acquire_async(self, thread_id=None, *, user_id=None):
            self.acquire_calls.append((thread_id, user_id))
            acquire_started.set()
            await allow_acquire.wait()
            return self.sandbox.id

        def release(self, sandbox_id):
            raise RuntimeError("rollback failed")

    provider = _FailingRollbackProvider()
    manager = SandboxLeaseManager(provider)
    acquire_task = asyncio.create_task(manager.acquire_async("cancelled", "thread-1", user_id="user-1"))
    await acquire_started.wait()

    with caplog.at_level("WARNING", logger="deerflow.sandbox.lease"):
        acquire_task.cancel()
        allow_acquire.set()
        with pytest.raises(asyncio.CancelledError):
            await acquire_task

    assert "Cancelled sandbox acquire rollback failed during reconciliation" in caplog.text
    assert "rollback failed" in caplog.text


@pytest.mark.anyio
async def test_cancelled_async_release_logs_reconciliation_failure(caplog) -> None:
    release_started = threading.Event()
    allow_release_failure = threading.Event()

    class _FailingCancelledReleaseProvider(_LeaseProvider):
        def release(self, sandbox_id):
            release_started.set()
            assert allow_release_failure.wait(timeout=10)
            raise RuntimeError("provider release failed")

    provider = _FailingCancelledReleaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "cancelled",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
    )
    release_task = asyncio.create_task(manager.release_async("cancelled"))
    assert await asyncio.to_thread(release_started.wait, 10)

    with caplog.at_level("WARNING", logger="deerflow.sandbox.lease"):
        release_task.cancel()
        allow_release_failure.set()
        with pytest.raises(asyncio.CancelledError):
            await release_task

    assert "Cancelled sandbox release failed during reconciliation" in caplog.text
    assert "provider release failed" in caplog.text


@pytest.mark.anyio
async def test_cancelled_async_cancel_logs_provider_failure(caplog, monkeypatch) -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain("owner", "shared", thread_id="t", user_id="u")
    cancel_started = threading.Event()
    allow_failure = threading.Event()

    def fail_cancel(_owner_id):
        cancel_started.set()
        assert allow_failure.wait(5)
        raise RuntimeError("provider command cancellation failed")

    monkeypatch.setattr(provider.sandbox, "cancel_command_scope", fail_cancel)
    task = asyncio.create_task(manager.cancel_async("owner"))
    try:
        assert await asyncio.to_thread(cancel_started.wait, 5)
        with caplog.at_level("WARNING", logger="deerflow.sandbox.lease"):
            task.cancel("original cancellation")
            await asyncio.sleep(0)
            task.cancel("repeated cancellation")
            await asyncio.sleep(0)
            assert not task.done()
            allow_failure.set()
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await task
        assert any(record.levelname == "WARNING" and record.exc_info is not None and str(record.exc_info[1]) == "provider command cancellation failed" for record in caplog.records)
        assert manager.binding_for("owner") == "shared"
    finally:
        allow_failure.set()
        await asyncio.gather(task, return_exceptions=True)
        manager.close()


@pytest.mark.anyio
async def test_repeated_cancellation_waits_for_async_release_reconciliation() -> None:
    release_started = threading.Event()
    allow_release = threading.Event()

    class _BlockingReleaseProvider(_LeaseProvider):
        def release(self, sandbox_id):
            release_started.set()
            assert allow_release.wait(timeout=10)
            super().release(sandbox_id)

    provider = _BlockingReleaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "cancelled",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
    )
    release_task = asyncio.create_task(manager.release_async("cancelled"))
    assert await asyncio.to_thread(release_started.wait, 10)

    for _ in range(3):
        release_task.cancel()
        await asyncio.sleep(0)
    try:
        assert not release_task.done()
        allow_release.set()
        with pytest.raises(asyncio.CancelledError):
            await release_task

        assert manager.binding_for("cancelled") is None
        assert provider.release_calls == ["shared"]
    finally:
        allow_release.set()
        manager.close()


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["release_async", "cancel_async"])
async def test_lease_waiter_leaves_default_executor_available(operation, monkeypatch):
    """The holder needs the default executor before it can drop the scope lock."""
    loop = asyncio.get_running_loop()
    run = loop.run_in_executor
    manager = SandboxLeaseManager(_LeaseProvider())
    manager.retain("old", "shared", thread_id="t", user_id="u")
    waiting = asyncio.Event()
    checkout = manager._serializer._checkout

    def observe_checkout(key):
        entry = checkout(key)
        loop.call_soon_threadsafe(waiting.set)
        return entry

    waiter = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(loop, "run_in_executor", lambda executor, fn, *args: run(pool if executor is None else executor, fn, *args))
        try:
            async with manager._serializer.hold_async(("u", "t")):
                monkeypatch.setattr(manager._serializer, "_checkout", observe_checkout)
                waiter = asyncio.create_task(getattr(manager, operation)("old"))
                await asyncio.wait_for(waiting.wait(), timeout=10)
                await asyncio.wait_for(asyncio.to_thread(lambda: None), timeout=3)
                assert not waiter.done()
        finally:
            try:
                if waiter is not None:
                    await asyncio.wait_for(waiter, timeout=5)
                if operation == "cancel_async":
                    assert manager.binding_for("old") == "shared"
                    manager.release("old")
                assert manager.binding_for("old") is None
            finally:
                manager.close()


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["release_async", "cancel_async"])
@pytest.mark.parametrize("workers", [1, 4])
async def test_lease_cleanup_completes_with_write_checks_queued_ahead(operation, workers, monkeypatch):
    from langgraph.prebuilt.tool_node import ToolCallRequest

    from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    manager = SandboxLeaseManager(_LeaseProvider())
    manager.retain("old", "shared", thread_id="t", user_id="u")
    allow_writes = threading.Event()
    cleanup_submitted = asyncio.Event()
    default_cleanup = []
    checked = set()

    def read_content(runtime, path):
        ref = manager.acquire_ref(runtime.owner, "t", user_id="u")
        checked.add(runtime.owner)
        return ref.sandbox.read_file(path)

    middleware = ReadBeforeWriteMiddleware(content_reader=read_content)
    tasks = []
    with ThreadPoolExecutor(max_workers=workers) as pool:

        def observe_cleanup(executor, fn, *args):
            future = submit(pool if executor is None else executor, fn, *args)
            if executor is None:
                default_cleanup.append(future)
            cleanup_submitted.set()
            return future

        monkeypatch.setattr(loop, "run_in_executor", observe_cleanup)
        try:
            tasks.extend(submit(pool, allow_writes.wait, 10) for _ in range(workers))
            for i in range(workers):
                request = ToolCallRequest(
                    tool_call={"name": "write_file", "args": {"path": "/mnt/user-data/workspace/file.txt"}, "id": f"write-{i}"},
                    tool=None,
                    state={"messages": []},
                    runtime=SimpleNamespace(context={}, owner=f"writer-{i}"),
                )
                tasks.append(submit(pool, middleware._check_write_gate, request))
            tasks.append(asyncio.create_task(getattr(manager, operation)("old")))

            await asyncio.wait_for(cleanup_submitted.wait(), 5)
            allow_writes.set()
            _, pending = await asyncio.wait(tasks, timeout=3)
            assert not pending, "cleanup and the earlier same-scope write checks must all complete"
            await asyncio.gather(*tasks)
            assert checked == {f"writer-{i}" for i in range(workers)}
            assert manager.binding_for("old") == (None if operation == "release_async" else "shared")
        finally:
            allow_writes.set()
            # The old implementation queues cleanup behind the blocked writes.
            # Cancel that queued submission after a failed assertion to drop the lock.
            for future in default_cleanup:
                future.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            manager.close()


def test_new_acquire_waits_until_last_release_transition_finishes() -> None:
    release_started = threading.Event()
    allow_release = threading.Event()

    class _BlockingReleaseProvider(_LeaseProvider):
        def release(self, sandbox_id):
            release_started.set()
            allow_release.wait(timeout=1)
            super().release(sandbox_id)

    provider = _BlockingReleaseProvider()
    manager = SandboxLeaseManager(provider)
    manager.retain(
        "first",
        "shared",
        thread_id="thread-1",
        user_id="user-1",
    )

    release_thread = threading.Thread(target=manager.release, args=("first",))
    acquire_thread = threading.Thread(
        target=manager.acquire,
        args=("second", "thread-1"),
        kwargs={"user_id": "user-1"},
    )
    release_thread.start()
    assert release_started.wait(timeout=10)
    acquire_thread.start()

    acquire_thread.join(timeout=0.05)
    assert acquire_thread.is_alive()

    allow_release.set()
    release_thread.join(timeout=1)
    acquire_thread.join(timeout=1)
    assert not release_thread.is_alive()
    assert not acquire_thread.is_alive()
    assert provider.release_calls == ["shared"]
    assert manager.binding_for("second") == "shared"


@pytest.mark.anyio
async def test_reused_id_keeps_old_cancellation_and_pending_release_with_its_client():
    provider = _InstanceProvider()
    manager = SandboxLeaseManager(provider)
    args = {"thread_id": "thread", "user_id": "user"}
    old = manager.acquire_ref("lead", **args)
    fork = manager.reuse_or_acquire_ref("fork", old.sandbox_id, thread_id="child", user_id="user", allow_unscoped_borrow=True, release_on_last=False)
    assert fork == old

    # This backend replaced its client between tool calls, retaining the logical id.
    provider.sandbox = _LeaseSandbox(old.sandbox_id)
    new = await manager.reuse_or_acquire_ref_async("lead", old.sandbox_id, **args)
    assert new.sandbox_id == old.sandbox_id
    assert new.sandbox is provider.sandbox and new != old
    assert provider.released_refs == []  # the fork still holds the previous generation

    # A late cleanup for this same owner must not unbind its new lease.
    await manager.release_async("lead", expected_ref=old)
    assert manager.binding_for("lead") == new.sandbox_id
    manager.cancel("fork", reset=True)
    await manager.release_async("fork")
    assert old.sandbox.released_scopes == ["fork", "fork"]
    assert new.sandbox.released_scopes == []
    assert provider.released_refs == [old]

    manager.release("lead")
    await manager.release_async("lead")
    assert new.sandbox.released_scopes == ["lead"]
    assert provider.released_refs == [old, new]
    assert provider.release_calls == []
    manager.close()


@pytest.mark.anyio
async def test_old_release_during_scoped_lookup_keeps_the_new_generation_admissible(monkeypatch):
    provider = _InstanceProvider()
    manager = SandboxLeaseManager(provider)
    old = manager.acquire_ref("old", "thread", user_id="user")
    provider.sandbox = _LeaseSandbox(old.sandbox_id)
    lookup_started = threading.Event()
    return_client = threading.Event()
    original_lookup = provider.get_scoped

    def paused_lookup(sandbox_id, *, thread_id, user_id):
        sandbox = original_lookup(sandbox_id, thread_id=thread_id, user_id=user_id)
        lookup_started.set()
        assert return_client.wait(timeout=10)
        return sandbox

    monkeypatch.setattr(provider, "get_scoped", paused_lookup)
    # Fork/parent admissions can hold different per-thread serializers.
    waiter = asyncio.create_task(asyncio.to_thread(manager.reuse_or_acquire_ref, "new", old.sandbox_id, thread_id="other", user_id="user"))
    try:
        assert await asyncio.to_thread(lookup_started.wait, 10)
        await manager.release_async("old")
    finally:
        return_client.set()
    try:
        new = await waiter
        assert new.sandbox is provider.sandbox
        assert provider.acquire_calls == [("thread", "user")]
        assert provider.released_refs == [old]
    finally:
        manager.release("new")
        manager.close()


@pytest.mark.anyio
async def test_cancelled_unbound_acquire_rolls_back_only_its_returned_generation(monkeypatch):
    provider = _InstanceProvider()
    manager = SandboxLeaseManager(provider)
    captured = asyncio.Event()
    finish_acquire = asyncio.Event()
    old = SandboxInstanceRef(provider.sandbox.id, provider.sandbox)

    async def delayed_acquire(thread_id=None, *, user_id=None):
        ref = provider.acquire_instance(thread_id, user_id=user_id)
        captured.set()
        await finish_acquire.wait()
        return ref

    monkeypatch.setattr(provider, "acquire_instance_async", delayed_acquire)
    waiter = asyncio.create_task(manager.acquire_ref_async("cancelled", "parent", user_id="user"))
    try:
        await asyncio.wait_for(captured.wait(), timeout=10)
        waiter.cancel()
        provider.sandbox = _LeaseSandbox(old.sandbox_id)
        new = manager.reuse_or_acquire_ref("live", old.sandbox_id, thread_id="child", user_id="user", allow_unscoped_borrow=True)
        finish_acquire.set()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert provider.released_refs == [old]
        assert manager.binding_for("cancelled") is None
        assert manager.binding_for("live") == new.sandbox_id
        assert new.sandbox.released_scopes == []
        manager.release("live")
        assert provider.released_refs == [old, new]
    finally:
        finish_acquire.set()
        manager.close()


@pytest.mark.anyio
async def test_failed_admission_during_teardown_settles_its_unbound_generation():
    from deerflow.sandbox.lease import SandboxClientTeardownInProgressError

    provider = _InstanceProvider()
    manager = SandboxLeaseManager(provider)
    old = SandboxInstanceRef(provider.sandbox.id, provider.sandbox)
    reserved = threading.Event()
    finish_teardown = threading.Event()

    def exclusive_cleanup():
        with manager.reserve_idle_teardown(old) as granted:
            assert granted
            reserved.set()
            assert finish_teardown.wait(timeout=10)

    worker = asyncio.create_task(asyncio.to_thread(exclusive_cleanup))
    try:
        assert await asyncio.to_thread(reserved.wait, 10)
        with pytest.raises(SandboxClientTeardownInProgressError):
            await manager.acquire_ref_async("racing-acquire", "thread", user_id="user")
        assert manager.binding_for("racing-acquire") is None
        assert not provider.released_refs
    finally:
        finish_teardown.set()
        await worker
        manager.close()
    # No holder was admitted. The competing reservation has now drained, so
    # cleanup can finish even when this scope is never acquired again.
    assert provider.released_refs == [old]


@pytest.mark.anyio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_owner_can_relinquish_a_sealed_generation_and_acquire_once(asynchronous):
    class DrainingProvider(_InstanceProvider):
        sealed: SandboxInstanceRef | None = None

        def get(self, sandbox_id):
            return None if self.sealed is not None else super().get(sandbox_id)

        def acquire_instance(self, thread_id=None, *, user_id=None):
            if self.sealed is not None and self.sealed not in self.released_refs:
                self.acquire_calls.append((thread_id, user_id))
                raise SandboxRecoveryDrainRequired(self.sealed)
            if self.sealed is not None:
                self.sandbox = _LeaseSandbox(self.sealed.sandbox_id)
                self.sealed = None
            return super().acquire_instance(thread_id, user_id=user_id)

    provider = DrainingProvider()
    manager = SandboxLeaseManager(provider)
    args = {"thread_id": "thread", "user_id": "user"}
    old = manager.acquire_ref("first", **args)
    manager.reuse_or_acquire_ref("second", old.sandbox_id, **args)
    provider.sealed = old
    try:
        # Each execution can relinquish only its own copy of the sealed client.
        # The first cannot start a replacement over the second holder.
        with pytest.raises(SandboxRecoveryDrainRequired) as deferred:
            if asynchronous:
                await manager.acquire_ref_async("first", **args)
            else:
                manager.acquire_ref("first", **args)
        assert deferred.value.ref == old
        assert manager.binding_for("first") is None
        assert manager.binding_for("second") == old.sandbox_id
        assert provider.released_refs == []
        assert len(provider.acquire_calls) == 2

        if asynchronous:
            new = await manager.reuse_or_acquire_ref_async("second", old.sandbox_id, **args)
        else:
            new = manager.reuse_or_acquire_ref("second", old.sandbox_id, **args)
        assert new.sandbox_id == old.sandbox_id
        assert new.sandbox is not old.sandbox
        assert old.sandbox.released_scopes == []  # no cleanup RPC to the stale endpoint
        assert provider.released_refs == [old]
        assert len(provider.acquire_calls) == 4  # one deferred attempt and one retry
    finally:
        manager.release("second")
        manager.close()


@pytest.mark.anyio
async def test_failed_client_return_remains_retryable_after_same_id_replacement(monkeypatch):
    provider = _InstanceProvider()
    lease = await acquire_sandbox_client_lease(provider, "thread", user_id="user", owner_prefix="upload")
    original_owner = lease.owner_id
    old = SandboxInstanceRef(lease.sandbox_id, lease.sandbox)
    original_release = provider.release_instance
    attempts = []

    def fail_once(ref):
        attempts.append(ref)
        if len(attempts) == 1:
            raise OSError("temporary cleanup failure")
        original_release(ref)

    monkeypatch.setattr(provider, "release_instance", fail_once)
    manager = get_sandbox_lease_manager(provider)
    try:
        with pytest.raises(OSError, match="temporary cleanup failure"):
            await lease.release()
        assert lease.owner_id == original_owner
        assert manager.binding_for(original_owner) is None
        provider.sandbox = _LeaseSandbox(old.sandbox_id)
        new = await manager.acquire_ref_async("replacement", "thread", user_id="user")
        assert new != old
        await lease.release()
        await lease.release()
        assert attempts == [old, old]
        assert lease.owner_id is None
        assert provider.released_refs == [old]
        assert manager.binding_for("replacement") == new.sandbox_id
        assert new.sandbox.released_scopes == []
        assert old.sandbox.released_scopes == [original_owner]
        manager.release("replacement")
        assert provider.released_refs == [old, new]
    finally:
        discard_sandbox_lease_manager(provider)


@pytest.mark.anyio
async def test_later_same_scope_acquire_finishes_an_abandoned_failed_return(monkeypatch):
    provider = _InstanceProvider()
    manager = SandboxLeaseManager(provider)
    old = manager.acquire_ref("gone-request", "thread", user_id="alice")
    replacement = _LeaseSandbox("shared")
    attempts = []
    blocked = True

    def release(ref):
        attempts.append(ref)
        if blocked:
            raise OSError("persistent cleanup failure")
        if ref == old:
            provider.sandbox = replacement

    monkeypatch.setattr(provider, "release_instance", release)
    try:
        with pytest.raises(OSError):
            manager.release("gone-request")
        for owner in ("next-request", "another-request"):
            with pytest.raises(OSError, match="persistent cleanup failure"):
                await manager.reuse_or_acquire_ref_async(owner, old.sandbox_id, thread_id="thread", user_id="alice")
            assert manager.binding_for(owner) is None
        assert attempts == [old] * 3
        assert len(provider.acquire_calls) == 1

        blocked = False
        new = manager.acquire_ref("successful-request", "thread", user_id="alice")
        assert new.sandbox is replacement
        assert attempts == [old] * 4
        manager.release("gone-request", expected_ref=old)
        assert attempts == [old] * 4
        manager.release("successful-request")
        assert attempts[-1] == new
    finally:
        manager.close()


def test_is_borrowed_binding_tracks_borrow_replacement_and_release() -> None:
    provider = _LeaseProvider()
    manager = SandboxLeaseManager(provider)
    try:
        assert manager.is_borrowed_binding("unknown") is False

        borrowed_id = manager.reuse_or_acquire(
            "borrower",
            "shared",
            thread_id="child",
            user_id="user-1",
            release_on_last=False,
            allow_unscoped_borrow=True,
        )
        assert borrowed_id == "shared"
        assert manager.is_borrowed_binding("borrower") is True

        replaced_id = manager.reuse_or_acquire(
            "replacer",
            "evicted",
            thread_id="child",
            user_id="user-1",
            release_on_last=False,
            allow_unscoped_borrow=True,
        )
        assert replaced_id == "shared"
        assert manager.is_borrowed_binding("replacer") is False

        manager.release("borrower")
        assert manager.is_borrowed_binding("borrower") is False
        manager.release("replacer")
        assert manager.is_borrowed_binding("replacer") is False
    finally:
        manager.close()
