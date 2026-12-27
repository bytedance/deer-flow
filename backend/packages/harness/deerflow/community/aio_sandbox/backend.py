"""Abstract base class for sandbox provisioning backends."""

from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any, Literal

import httpx
import requests

from deerflow.utils.http_policy import control_plane_trust_env

from .sandbox_info import SandboxInfo

logger = logging.getLogger(__name__)

# The policy lives in ``deerflow.utils.http_policy`` so Gateway-side callers can
# apply it without importing this package (whose ``__init__`` loads the whole
# sandbox provider stack). Kept as a module-level name for the existing sandbox
# call sites and for tests that patch it here.
sandbox_http_trust_env = control_plane_trust_env


# The readiness deadline the local-container provider paths (sync and async)
# enforce before destroying a sandbox that never became ready. Tests that
# validate the shipped image must use this same budget: a longer one can
# pass while every real acquisition still fails.
SANDBOX_LOCAL_PROVIDER_READY_TIMEOUT = 60

InstanceProbe = Literal["ready", "gone", "replaced", "stopped", "incompatible", "unknown"]


def compare_generation(expected: SandboxInfo, observed_id: object) -> InstanceProbe | None:
    """Only compare immutable generations. A missing identifier cannot attest continuity."""
    if not expected.generation or not isinstance(observed_id, str) or not observed_id.strip():
        return "unknown"
    return None if expected.generation == observed_id else "replaced"


def probe_endpoint(info: SandboxInfo) -> InstanceProbe:
    """Make one bounded request to the verified generation's existing data plane."""
    with requests.Session() as session:
        session.trust_env = sandbox_http_trust_env(info.sandbox_url)
        try:
            response = session.get(f"{info.sandbox_url}/v1/sandbox", headers=info.request_headers, timeout=3, allow_redirects=False)
        except requests.RequestException:
            return "unknown"
        return "ready" if response.status_code == 200 else "unknown"


class SandboxCreationError(RuntimeError):
    """Preserve a rejected creation result for ownership-fenced cleanup."""

    def __init__(self, message: str, *, info: SandboxInfo):
        super().__init__(message)
        self.info = info


def wait_for_sandbox_ready(
    sandbox_url: str,
    timeout: int = 30,
    *,
    headers: Mapping[str, str] | None = None,
) -> bool:
    """Poll sandbox health endpoint until ready or timeout.

    Args:
        sandbox_url: URL of the sandbox (e.g. http://k3s:30001).
        timeout: Maximum time to wait in seconds.

    Returns:
        True if sandbox is ready, False otherwise.
    """
    # Measure the readiness budget on the monotonic clock and honor it the way
    # the async twin does. ``timeout`` is an elapsed-time budget, so a backward
    # wall-clock step (NTP correction, VM resume, manual change) must not stretch
    # the wait — which on the acquisition path would pin the thread far past
    # ``timeout`` — and a forward jump must not cut it short and destroy a sandbox
    # that was about to become ready. Clamp both the per-probe request timeout and
    # the inter-probe sleep to the remaining budget (``min(5.0, remaining)`` /
    # ``min(1.0, remaining)``) so a single slow probe plus its backoff cannot
    # overshoot ``timeout``, mirroring ``wait_for_sandbox_ready_async``.
    deadline = time.monotonic() + timeout
    with requests.Session() as session:
        session.trust_env = sandbox_http_trust_env(sandbox_url)
        if headers:
            session.headers.update(headers)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                response = session.get(f"{sandbox_url}/v1/sandbox", timeout=min(5.0, remaining))
                if response.status_code == 200:
                    return True
            except requests.exceptions.RequestException:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(1.0, remaining))
    return False


async def _settle(future: asyncio.Future[Any]) -> Any:
    """Await a future that owns a resource, even if this task is cancelled again.

    Cleanup must not be the thing that gets abandoned: the caller remembers its
    own cancellation and re-raises it once the resource is released.
    """
    while True:
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            if future.cancelled():
                raise


async def _open_client(**kwargs: Any) -> httpx.AsyncClient:
    """Build an ``httpx.AsyncClient`` without loading TLS trust on the event loop.

    The constructor resolves the system trust store synchronously, so it has to
    run in a thread. That alone is not enough: a cancellation can arrive while
    the worker is still inside the constructor, and then the await is abandoned
    while the thread goes on to hand back a live client that nobody closes. So
    own the construction as a task and, once cancelled, wait for it and close
    whatever it produced before the cancellation propagates. If either owned
    task fails or is itself cancelled, log it and re-raise the caller's original
    cancellation.
    """
    construction: asyncio.Task[httpx.AsyncClient] = asyncio.create_task(asyncio.to_thread(httpx.AsyncClient, **kwargs))
    try:
        return await asyncio.shield(construction)
    except asyncio.CancelledError:
        try:
            late_client = await _settle(construction)
        except (Exception, asyncio.CancelledError) as error:
            logger.error("Sandbox readiness HTTPX client construction failed after cancellation: %r", error)
        else:
            try:
                await _settle(asyncio.create_task(late_client.aclose()))
            except (Exception, asyncio.CancelledError) as error:
                logger.error("Closing a sandbox readiness HTTPX client built after cancellation failed: %r", error)
        raise


async def wait_for_sandbox_ready_async(
    sandbox_url: str,
    timeout: int = 30,
    poll_interval: float = 1.0,
    *,
    headers: Mapping[str, str] | None = None,
) -> bool:
    """Async variant of sandbox readiness polling.

    Use this from async runtime paths so sandbox startup waits do not block the
    event loop. The synchronous ``wait_for_sandbox_ready`` function remains for
    existing synchronous backend/provider call sites.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    client_kwargs: dict[str, object] = {
        "timeout": 5,
        "trust_env": sandbox_http_trust_env(sandbox_url),
    }
    if headers:
        client_kwargs["headers"] = dict(headers)
    # Construction loads TLS trust synchronously, off the loop, and owns the
    # client even when this coroutine is cancelled mid-construction.
    async with await _open_client(**client_kwargs) as client:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                response = await client.get(f"{sandbox_url}/v1/sandbox", timeout=min(5.0, remaining))
                if response.status_code == 200:
                    return True
            except httpx.RequestError:
                pass
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_interval, remaining))
    return False


class SandboxBackend(ABC):
    """Abstract base for sandbox provisioning backends.

    Two implementations:
    - LocalContainerBackend: starts Docker/Apple Container locally, manages ports
    - RemoteSandboxBackend: connects to a pre-existing URL (K8s service, external)
    """

    @abstractmethod
    def create(
        self,
        thread_id: str | None,
        sandbox_id: str,
        extra_mounts: list[tuple[str, str, bool]] | None = None,
        *,
        user_id: str | None = None,
        provision_lark_cli_runtime: bool = False,
        provision_lark_cli_broker: bool = False,
    ) -> SandboxInfo:
        """Create/provision a new sandbox.

        Args:
            thread_id: Thread ID for which the sandbox is being created. Useful for backends that want to organize sandboxes by thread.
            sandbox_id: Deterministic sandbox identifier.
            extra_mounts: Additional volume mounts as (host_path, container_path, read_only) tuples.
                Ignored by backends that don't manage containers (e.g., remote).
            user_id: User bucket that the sandbox should mount or provision for.
            provision_lark_cli_runtime: Ask the backend to provision the sandbox
                lark-cli runtime via its native mechanism (e.g. the provisioner's
                init container + emptyDir). Backends that can't do this ignore it.
            provision_lark_cli_broker: Ask the backend to provision a lark-cli
                broker sidecar (Pattern B, issue #4338) so credentials stay out of
                the sandbox. Supersedes ``provision_lark_cli_runtime`` when the
                backend supports it; backends that can't do this ignore it.

        Returns:
            SandboxInfo with connection details.
        """
        ...

    @abstractmethod
    def destroy(self, info: SandboxInfo) -> None:
        """Destroy/cleanup a sandbox and release its resources.

        Args:
            info: The sandbox metadata to destroy.
        """
        ...

    @abstractmethod
    def is_alive(self, info: SandboxInfo) -> bool | None:
        """Quick check whether a sandbox is still alive.

        This should be a lightweight check (e.g., container inspect)
        rather than a full health check.

        Args:
            info: The sandbox metadata to check.

        Returns:
            True if alive, False if unusable, or None if liveness is unknown.
        """
        ...

    @abstractmethod
    def discover(self, sandbox_id: str) -> SandboxInfo | None:
        """Try to discover an existing sandbox by its deterministic ID.

        Used for cross-process recovery: when another process started a sandbox,
        this process can discover it by the deterministic container name or URL.

        Args:
            sandbox_id: The deterministic sandbox ID to look for.

        Returns:
            SandboxInfo if found, including ``requires_replacement=True`` when
            the backend can identify an incompatible persisted provisioning
            policy without safely adopting it. Enumeration must not destroy
            resources; the provider owns replacement fencing. None otherwise.
        """
        ...

    def probe_instance(self, info: SandboxInfo) -> InstanceProbe:
        """Check a suspect client's generation and endpoint before returning it to service."""
        return "unknown"

    def is_absent(self, sandbox_id: str) -> bool:
        """Prove that no runtime exists under this logical ID, even if stopped.

        Unknown/unavailable runtimes must never return True. Backends without
        an authoritative absence check retain their quarantine fences.
        """
        return False

    def complete_absent_teardown(self, sandbox_id: str) -> None:
        """Finish cleanup bookkeeping after authoritative runtime absence.

        The provider must confirm ``is_absent(sandbox_id) is True`` and hold
        both its local teardown reservation and cross-worker teardown lease
        throughout this call. Implementations may release pending resources
        scoped to this absent logical ID. Failure must raise so quarantine is
        retained and cleanup can be retried before creating a replacement.
        Backends without pending cleanup require no completion work.
        """

    def retire_replaced_instance(self, info: SandboxInfo) -> None:
        """Return process-local resources held for a verified obsolete generation."""

    def inspect_runtime(self, sandbox_id: str) -> SandboxInfo | None:
        """Inspect the runtime generation independently of endpoint readiness.

        Return None only after confirming no resource has this logical ID,
        including stopped or terminating resources. Unavailable or unsupported
        inspections must raise rather than imply absence.
        """
        raise RuntimeError(f"Runtime inspection is unavailable for sandbox {sandbox_id}")

    def list_running(self) -> list[SandboxInfo]:
        """Enumerate all running sandboxes managed by this backend.

        Used for startup reconciliation: when the process restarts, it needs
        to discover containers started by previous processes so they can be
        adopted into the warm pool or destroyed if idle too long.

        The default implementation returns an empty list, which is correct
        for backends that manage no enumerable local resources. A backend that
        does enumerate returns an empty list only after a successful enumeration
        that found nothing; a failure to enumerate raises ``RuntimeError``
        instead of implying absence. ``RemoteSandboxBackend`` overrides this and
        enumerates the provisioner's sandboxes.
        Enumeration must be read-only. Backends report resources that need
        replacement through ``SandboxInfo.requires_replacement`` so the
        provider can apply ownership and local teardown fencing first.

        Returns:
            A list of SandboxInfo for all currently running sandboxes.
        """
        return []
