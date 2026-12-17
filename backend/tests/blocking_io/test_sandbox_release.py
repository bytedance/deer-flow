"""Regression anchor: sandbox release must not block the event loop.

``AioSandboxProvider.release()`` refreshes the ownership lease
(``_refresh_ownership`` -> store ``renew``/``claim``), which is blocking
filesystem or network IO depending on the backend. It runs from
``SandboxMiddleware`` at the end of every turn: the async gateway path
(``aafter_agent``) offloads it with ``asyncio.to_thread``, so the store round
trip stays off the loop. This pins that offload — a refactor that dropped it
(or wired ``aafter_agent`` to call ``release`` directly) would put a Redis round
trip on the event loop for sync graph execution, as flagged in review of
PR #4221.

The ownership store is injected as a **blocking probe** whose every method does
real file IO, so the anchor keeps its teeth regardless of the configured backend
(the default ``memory`` store does no IO to catch; redis does network IO).
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langgraph.runtime import Runtime

from deerflow.config.app_config import AppConfig
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.config.paths import Paths
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.sandbox import tools
from deerflow.sandbox.lease import discard_sandbox_lease_manager, ensure_sandbox_lease_owner, get_sandbox_lease_manager, release_sandbox_execution_lease_async
from deerflow.sandbox.local.local_sandbox_provider import LocalSandboxProvider
from deerflow.sandbox.middleware import SandboxMiddleware
from deerflow.sandbox.sandbox_provider import reset_sandbox_provider, set_sandbox_provider

pytestmark = pytest.mark.asyncio


@pytest.fixture
def deferred_skill_anchor(tmp_path, monkeypatch):
    skills_root = tmp_path / "skills"
    source = skills_root / "public" / "demo" / "SKILL.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\nname: demo\ndescription: Demo skill\n---\n\nDemo.\n", encoding="utf-8")
    paths = Paths(base_dir=tmp_path)
    config = AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider", allow_host_bash=False))
    config.skills.path = str(skills_root)
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    extensions = ExtensionsConfig()
    monkeypatch.setattr(ExtensionsConfig, "from_file", lambda *args, **kwargs: extensions)
    monkeypatch.setattr("deerflow.config.extensions_config.get_extensions_config", lambda: extensions)
    monkeypatch.setattr("deerflow.sandbox.security.get_app_config", lambda: config)
    sync_threads = []

    class ProbedProvider(LocalSandboxProvider):
        def sync_agent_skills(self, sandbox_id, *, thread_id, user_id, projection):
            assert (projection.public / "demo" / "SKILL.md").read_text(encoding="utf-8") == source.read_text(encoding="utf-8")
            sync_threads.append(threading.get_ident())

    return ProbedProvider(), config, sync_threads


async def test_deferred_skill_view_prepares_and_synchronizes_off_the_loop(deferred_skill_anchor):
    provider, config, sync_threads = deferred_skill_anchor
    loop_thread = threading.get_ident()
    set_sandbox_provider(provider)
    runtime = Runtime(context={"thread_id": "skill-anchor", "user_id": "alice"})
    state = {}
    try:
        middleware = SandboxMiddleware(available_skills={"demo"}, isolate_skill_files=True, app_config=config)
        await middleware.abefore_agent(state, runtime)
        tool_runtime = SimpleNamespace(context=runtime.context, state=state, config={})
        sandbox = await tools.ensure_sandbox_initialized_async(tool_runtime)
        assert state["sandbox"] == {"sandbox_id": sandbox.id}
        assert len(sync_threads) == 1
        assert sync_threads[0] != loop_thread
    finally:
        await release_sandbox_execution_lease_async(runtime.context)
        await asyncio.to_thread(reset_sandbox_provider)


class _BlockingProbeStore:
    """Ownership store whose every operation does real blocking file IO."""

    supports_cross_process = True

    def __init__(self, probe_path: Path):
        self._probe_path = probe_path
        self._probe_path.write_text("owner", encoding="utf-8")

    @property
    def owner_id(self) -> str:
        return "worker-blockingio"

    def _blocking_touch(self) -> str:
        return self._probe_path.read_text(encoding="utf-8")

    def take(self, sandbox_id: str) -> bool:
        self._blocking_touch()
        return True

    def claim(self, sandbox_id: str, *, for_destroy: bool = False) -> bool:
        self._blocking_touch()
        return True

    def renew(self, sandbox_id: str):
        from deerflow.community.aio_sandbox.ownership import RenewOutcome

        self._blocking_touch()
        return RenewOutcome.RENEWED

    def release(self, sandbox_id: str) -> None:
        self._blocking_touch()

    def owner(self, sandbox_id: str) -> str | None:
        return self._blocking_touch()

    def close(self) -> None:
        pass


def _make_provider_with_active_sandbox(tmp_path: Path, sandbox_id: str):
    """A real provider (no ``__init__``) holding one active sandbox to release."""
    from deerflow.community.aio_sandbox.aio_sandbox_provider import AioSandboxProvider
    from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo
    from deerflow.config.sandbox_config import SandboxOwnershipConfig
    from deerflow.sandbox.acquire_serialization import AcquireSerializer

    provider = AioSandboxProvider.__new__(AioSandboxProvider)
    provider._lock = threading.Lock()
    sandbox = MagicMock()
    sandbox.requires_container_recycle = False
    provider._sandboxes = {sandbox_id: sandbox}
    provider._active_sandbox_identity = {sandbox_id: ("default", "thread-1")}
    provider._sandbox_infos = {
        sandbox_id: SandboxInfo(
            sandbox_id=sandbox_id,
            sandbox_url="http://localhost:8080",
            container_name=f"deer-flow-sandbox-{sandbox_id}",
            created_at=1.0,
        )
    }
    provider._thread_sandboxes = {("default", "thread-1"): sandbox_id}
    provider._acquire_serializer = AcquireSerializer(thread_name_prefix="aio-sandbox-lock-wait")
    provider._last_activity = {sandbox_id: 1.0}
    provider._warm_pool = {}
    provider._warm_pool_identity = {}
    provider._unowned_since = {}
    provider._local_teardown = set()
    provider._acquire_epoch = {}
    provider._acquire_epoch_counter = 0
    provider._acquire_inflight = {}
    provider._shutdown_called = False
    provider._idle_checker_stop = threading.Event()
    provider._idle_checker_thread = None
    provider._renewal_stop = threading.Event()
    provider._renewal_thread = None
    provider._config = {"idle_timeout": 600, "replicas": 3}
    provider._backend = MagicMock()
    provider._owner_id = "worker-blockingio"
    provider._ownership_config = SandboxOwnershipConfig()
    provider._ownership = _BlockingProbeStore(tmp_path / "ownership-probe")
    return provider


async def test_aafter_agent_offloads_release_off_the_event_loop(tmp_path, monkeypatch):
    """The async release hook must keep the ownership-store round trip off-loop.

    If it regresses to calling ``release`` directly, the probe's file IO trips
    the strict Blockbuster gate.
    """
    import deerflow.sandbox.middleware as mw_mod

    provider = _make_provider_with_active_sandbox(tmp_path, "sb-release")
    monkeypatch.setattr(mw_mod, "get_sandbox_provider", lambda: provider)

    mw = mw_mod.SandboxMiddleware()
    state = {"sandbox": {"sandbox_id": "sb-release"}}

    runtime = Runtime(context={"thread_id": "thread-1", "user_id": "default"})
    owner = ensure_sandbox_lease_owner(runtime.context)
    manager = get_sandbox_lease_manager(provider)
    with ThreadPoolExecutor(max_workers=1) as acquire_worker:
        provider._acquire_worker_executor = acquire_worker
        try:
            # A real execution binds its concrete client before terminal cleanup.
            await manager.reuse_or_acquire_ref_async(owner, "sb-release", thread_id="thread-1", user_id="default")
            await mw.aafter_agent(state, runtime)
        finally:
            discard_sandbox_lease_manager(provider)

    # The release actually happened (parked in the warm pool), so the anchor is
    # exercising the real path, not a no-op.
    assert "sb-release" in provider._warm_pool


async def test_after_agent_with_only_a_checkpoint_never_parks_a_replacement(tmp_path, monkeypatch):
    import deerflow.sandbox.middleware as mw_mod

    provider = _make_provider_with_active_sandbox(tmp_path, "shared-id")
    monkeypatch.setattr(mw_mod, "get_sandbox_provider", lambda: provider)
    state = {"sandbox": {"sandbox_id": "shared-id"}}
    runtime = Runtime(context={"thread_id": "thread-1", "user_id": "default"})

    await SandboxMiddleware().aafter_agent(state, runtime)

    assert provider.get("shared-id") is provider._sandboxes["shared-id"]
    assert not provider._warm_pool


async def test_release_on_loop_trips_the_gate(tmp_path):
    """Meta-check: prove the probe has teeth, so the test above is not vacuous.

    Calling ``release`` directly on the event loop must raise, otherwise the
    offload anchor could pass because the store quietly stopped doing IO.
    """
    from blockbuster import BlockingError

    provider = _make_provider_with_active_sandbox(tmp_path, "sb-onloop")

    with pytest.raises(BlockingError):
        provider.release("sb-onloop")
