"""Render acquire_async must keep the synchronous SDK off the event loop.

The fake client below does real file IO in ``create`` and ``exec``, the SDK
calls on the cold-create and warm-reclaim paths. A regression that moves either
path onto the loop trips the Blockbuster gate.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from blockbuster import BlockingError
from test_render_sandbox_provider import FakeClient

from deerflow.community.render_sandbox import provider as provider_module
from deerflow.community.render_sandbox.provider import RenderSandboxProvider

pytestmark = pytest.mark.asyncio


class _FileIOProbingClient(FakeClient):
    """Fake SDK client whose calls do real blocking file IO at the boundary."""

    def __init__(self, probe_dir: Path) -> None:
        super().__init__()
        self._probe_dir = probe_dir
        self.probes = 0

    def _probe(self) -> None:
        self.probes += 1
        (self._probe_dir / f"call-{self.probes}.probe").write_text("x" * 4096)

    def create(self, **kwargs):
        self._probe()
        return super().create(**kwargs)

    def exec(self, sandbox_id, command):
        self._probe()
        return super().exec(sandbox_id, command)


def _install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[RenderSandboxProvider, _FileIOProbingClient]:
    config = SimpleNamespace(sandbox=SimpleNamespace(api_key="rnd_test", workspace_id="tea-test", idle_timeout=0))
    monkeypatch.setattr(provider_module, "get_app_config", lambda: config)
    monkeypatch.setattr(provider_module.atexit, "register", lambda fn: None)
    provider = RenderSandboxProvider()
    client = _FileIOProbingClient(tmp_path)
    provider._client = client
    return provider, client


async def test_cold_acquire_and_warm_reclaim_stay_off_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    provider, client = _install(monkeypatch, tmp_path)
    try:
        first, second = await asyncio.gather(
            provider.acquire_async("thread-anchor", user_id="u-anchor"),
            provider.acquire_async("thread-anchor", user_id="u-anchor"),
        )
        assert first == second
        assert len(client.created) == 1

        provider.release(first)
        probes_before_reclaim = client.probes
        assert await provider.acquire_async("thread-anchor", user_id="u-anchor") == first
        # The reclaim ran its health-check exec (file IO) off the loop.
        assert client.probes > probes_before_reclaim
        assert len(client.created) == 1
    finally:
        provider.shutdown()


async def test_sync_acquire_on_loop_trips_the_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Meta-check: a synchronous acquire on the loop must be caught."""
    provider, _client = _install(monkeypatch, tmp_path)
    try:
        with pytest.raises(BlockingError):
            provider.acquire("thread-anchor", user_id="u-anchor")
    finally:
        provider.shutdown()
