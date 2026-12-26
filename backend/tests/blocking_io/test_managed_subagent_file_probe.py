"""The startup volume probe runs once, off the Gateway event loop."""

from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from app.gateway import app as gateway_app
from app.gateway import deps
from deerflow.config.app_config import AppConfig
from deerflow.config.paths import Paths
from deerflow.sandbox import sandbox_provider


class _ReachedNextStartupCheck(Exception):
    pass


@pytest.fixture
def volume_paths(tmp_path, monkeypatch):
    paths = Paths(base_dir=tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    return paths


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", [None, "file", "db"], ids=["default-file", "explicit-file", "database"])
async def test_lifespan_probes_only_file_storage_off_loop(volume_paths, monkeypatch, backend):
    for name in ("GATEWAY_WORKERS", "WEB_CONCURRENCY", "DEER_FLOW_MULTI_INSTANCE"):
        monkeypatch.delenv(name, raising=False)
    paths = volume_paths
    config = AppConfig(sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"}, database={"backend": "sqlite"})
    if backend is not None:
        config.agent_storage.backend = backend
    loop_thread = threading.get_ident()
    probe_threads = []
    original_link = deps.os.link

    def observed_link(source, destination):
        probe_threads.append(threading.get_ident())
        original_link(source, destination)

    def reached_next_check(_config):
        raise _ReachedNextStartupCheck

    monkeypatch.setattr(deps.os, "link", observed_link)
    # Stop after the real startup probe, before opening any runtime resources.
    monkeypatch.setattr(deps, "_validate_login_throttle_storage", reached_next_check)
    with pytest.raises(_ReachedNextStartupCheck):
        async with deps.langgraph_runtime(FastAPI(), config):
            pytest.fail("the following startup check must abort this focused test")

    if backend == "db":
        assert probe_threads == []
        assert not paths.managed_subagents_dir.exists()
    else:
        assert len(probe_threads) == 1
        assert probe_threads[0] != loop_thread
        assert list(paths.managed_subagents_dir.iterdir()) == []


@pytest.fixture
def sandbox_bind_probe_file(tmp_path):
    probe_file = tmp_path / "sandbox-bind-probe.txt"
    probe_file.write_text("ok", encoding="utf-8")
    return probe_file


@pytest.mark.asyncio
async def test_gateway_sandbox_binding_runs_off_loop_and_active_binding_read_is_pure(sandbox_bind_probe_file, monkeypatch):
    # Reading the active binding must remain pure in-memory on the event loop.
    assert sandbox_provider.get_active_sandbox_binding() is None

    loop_thread = threading.get_ident()
    bind_threads: list[int] = []
    original_validate = sandbox_provider.resolve_and_validate_sandbox_config

    def observed_validate(sandbox_config, *, descriptor=None):
        bind_threads.append(threading.get_ident())
        # Perform real filesystem I/O so Blockbuster fails immediately if this ever runs on the loop.
        assert sandbox_bind_probe_file.read_text(encoding="utf-8") == "ok"
        return original_validate(sandbox_config, descriptor=descriptor)

    @asynccontextmanager
    async def noop_runtime(_app, _config):
        yield AsyncMock()

    pool = SimpleNamespace(close_all=AsyncMock())
    monkeypatch.setattr(sandbox_provider, "resolve_and_validate_sandbox_config", observed_validate)
    monkeypatch.setattr(gateway_app, "langgraph_runtime", noop_runtime)
    monkeypatch.setattr("deerflow.mcp.session_pool.get_session_pool", lambda: pool)

    config = AppConfig(sandbox={"use": "local"}, database={"backend": "memory"})
    app = FastAPI()
    async with gateway_app._runtime_with_mcp_pool_shutdown(app, config):
        binding = sandbox_provider.get_active_sandbox_binding()
        assert binding is not None
        assert binding.provider_id == "local"
        assert app.state.sandbox_binding is binding

    assert len(bind_threads) == 1
    assert bind_threads[0] != loop_thread
    assert sandbox_provider.get_active_sandbox_binding() is None
    assert app.state.sandbox_binding is None
