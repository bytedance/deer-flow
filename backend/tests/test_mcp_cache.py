"""Tests for MCP tools cache staleness detection (``deerflow.mcp.cache``).

Regression coverage for the content-signature invalidation fix. The cache used
to invalidate on a strict extensions-config *mtime* ``>`` comparison and tracked
no resolved path, so it missed three real edit patterns that leave stale MCP
tools serving in the LangGraph-embedded runtime and every non-writer worker:

1. content change with an unchanged mtime (same-second edit; object-store /
   network mounts that do not bump mtime),
2. content change with a backward mtime (``git checkout``, ``cp -p`` / backup
   restore, ``tar`` / ``rsync`` preserving timestamps),
3. a resolved-path switch to a different config file whose mtime is <= the one
   recorded at initialization.

The fix mirrors ``deerflow.config.app_config``'s ``(path, (mtime, size,
sha256))`` detection so both runtime-editable config files share one staleness
signal. These tests fail on the pre-fix code (cases 1-3 return ``False``) and
pass afterwards.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
from pathlib import Path

import pytest
from support.symlinks import symlink_or_skip

import deerflow.mcp.cache as cache_module
from deerflow.config.extensions_config import ExtensionsConfig, atomic_write_extensions_config
from deerflow.config.file_signature import get_config_signature

_MISSING = object()

# Module globals that hold cache state. Snapshotted and restored around every
# test so an initialized cache — or an asyncio lock bound to a closed loop —
# cannot leak between tests. ``_config_mtime`` is the pre-fix global name and is
# tracked too so the same fixture works when the source fix is reverted.
_TRACKED_GLOBALS = (
    "_mcp_tools_cache",
    "_cache_initialized",
    "_config_path",
    "_config_signature",
    "_config_mtime",
    "_init_lock",
    "_init_condition",
    "_initializing_generation",
    "_cache_generation",
    "_mcp_config_snapshot",
    "_initialized_without_config",
    "_cache_reset_marker_state",
    "_applied_mcp_revision",
    "_server_tool_cache",
)


def _write_extensions_config(
    path: Path,
    servers: dict,
    *,
    skills: dict | None = None,
    interceptors: list | str | None = None,
) -> None:
    payload: dict = {"mcpServers": servers, "skills": skills or {}}
    if interceptors is not None:
        payload["mcpInterceptors"] = interceptors
    path.write_text(json.dumps(payload), encoding="utf-8")


def _server(command: str = "npx") -> dict:
    return {"enabled": True, "type": "stdio", "command": command}


@pytest.fixture()
def cache_globals():
    """Snapshot/restore ``deerflow.mcp.cache`` module globals and reset the lock."""
    saved = {name: getattr(cache_module, name, _MISSING) for name in _TRACKED_GLOBALS}

    cache_module._mcp_tools_cache = None
    cache_module._cache_initialized = False
    cache_module._server_tool_cache = {}
    for name in (
        "_config_path",
        "_config_signature",
        "_config_mtime",
        "_mcp_config_snapshot",
        "_initialized_without_config",
        "_cache_reset_marker_state",
        "_applied_mcp_revision",
    ):
        if hasattr(cache_module, name):
            setattr(cache_module, name, None)
    # threading.Lock is safe across threads and does not bind to event loops,
    # so each test gets fresh coordination state for isolation.
    cache_module._init_lock = threading.RLock()
    cache_module._init_condition = threading.Condition(cache_module._init_lock)
    cache_module._initializing_generation = None
    cache_module._cache_generation = 0
    # ``_has_mcp_reconciliation_state`` now also counts durable-only deployment
    # bindings, so "never initialized" requires a fresh pool singleton too.
    from deerflow.mcp.session_pool import reset_session_pool

    reset_session_pool()

    try:
        yield
    finally:
        for name, value in saved.items():
            if value is _MISSING:
                if hasattr(cache_module, name):
                    delattr(cache_module, name)
            else:
                setattr(cache_module, name, value)


def _patch_discovery(monkeypatch, flat_fake):
    """Route a flat discovery fake through the grouped per-server entry point.

    These cache tests stub ``get_mcp_tools`` with "discovery returns these
    tools". Discovery now happens per server, so mirror the live prologue here:
    install a
    real binding for every selected stdio server and attribute the fake's flat
    tool list to the first selected server (the rest succeed with zero tools).
    The flattened ordering the tests assert is unchanged.
    """
    from deerflow.mcp.client import build_servers_config
    from deerflow.mcp.session_pool import get_session_pool, normalized_connection_fingerprint
    from deerflow.mcp.tools import ServerDiscoveryResult

    async def grouped(*, extensions_config, server_names=None, session_pool=None, personal_user_id=None):
        pool = session_pool if session_pool is not None else get_session_pool()
        connections = build_servers_config(extensions_config)
        selected = [name for name in connections if server_names is None or name in set(server_names)]
        tools = await flat_fake(extensions_config=extensions_config, session_pool=pool)
        groups = {}
        for index, name in enumerate(selected):
            connection = connections[name]
            is_stdio = connection.get("transport", "stdio") == "stdio"
            binding = pool.ensure_binding(name, normalized_connection_fingerprint(connection), domain="deployment") if is_stdio else None
            groups[name] = ServerDiscoveryResult(tools=tuple(tools) if index == 0 else (), pool=pool if is_stdio else None, binding=binding)
        return groups

    monkeypatch.setattr("deerflow.mcp.tools.get_mcp_tools_by_server", grouped)


def _initialize_against(monkeypatch, config_path: Path) -> None:
    """Populate the cache against ``config_path`` via the real init entry point.

    ``initialize_mcp_tools()`` records the resolved config path + content
    signature after loading tools; the tool load itself is stubbed so this stays
    a cache-state unit test with no real MCP servers.
    """
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(config_path))

    async def _fake_get_mcp_tools(**_kwargs):
        return []

    _patch_discovery(monkeypatch, _fake_get_mcp_tools)
    asyncio.run(cache_module.initialize_mcp_tools())
    assert cache_module._cache_initialized is True


def test_not_stale_before_initialization(cache_globals):
    """An uninitialized cache is never stale (preserved behavior)."""
    assert cache_module._cache_initialized is False
    assert cache_module._is_cache_stale() is False


def test_initialize_records_path_and_signature(cache_globals, monkeypatch, tmp_path):
    """initialize_mcp_tools records the resolved path and a full content signature."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})

    _initialize_against(monkeypatch, cfg)

    assert cache_module._config_path == cfg
    assert cache_module._config_signature is not None
    mtime, size, digest = cache_module._config_signature
    assert mtime == cfg.stat().st_mtime
    assert size == cfg.stat().st_size
    assert isinstance(digest, str) and len(digest) == 64  # sha256 hexdigest


def test_same_mtime_content_change_is_stale(cache_globals, monkeypatch, tmp_path):
    """Failure mode 1: content rewritten, mtime forced to stay identical."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)
    recorded_mtime = cfg.stat().st_mtime

    _write_extensions_config(cfg, {"srv1": _server(), "srv2": _server("uvx")})
    os.utime(cfg, (recorded_mtime, recorded_mtime))
    assert cfg.stat().st_mtime == recorded_mtime  # guard: mtime truly unchanged

    assert cache_module._is_cache_stale() is True


def test_backward_mtime_content_change_is_stale(cache_globals, monkeypatch, tmp_path):
    """Failure mode 2: content rewritten, mtime moved backward."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)
    recorded_mtime = cfg.stat().st_mtime

    _write_extensions_config(cfg, {"different": _server()})
    older = recorded_mtime - 100
    os.utime(cfg, (older, older))
    assert cfg.stat().st_mtime < recorded_mtime  # guard: mtime went backward

    assert cache_module._is_cache_stale() is True


def test_config_path_switch_is_stale(cache_globals, monkeypatch, tmp_path):
    """Failure mode 3: resolved path switches to a different file, mtime <= recorded."""
    cfg_a = tmp_path / "extensions_config.json"
    cfg_b = tmp_path / "other_extensions_config.json"
    _write_extensions_config(cfg_a, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg_a)
    recorded_mtime = cfg_a.stat().st_mtime

    _write_extensions_config(cfg_b, {"totally": _server("uvx")})
    older = recorded_mtime - 50
    os.utime(cfg_b, (older, older))  # a DIFFERENT file, mtime <= recorded

    # The resolver now points at cfg_b (e.g. DEER_FLOW_EXTENSIONS_CONFIG_PATH
    # was repointed, or default resolution now finds a different file).
    monkeypatch.setattr(
        ExtensionsConfig,
        "resolve_config_path",
        classmethod(lambda cls, config_path=None: cfg_b),
    )

    assert cache_module._is_cache_stale() is True


def test_unchanged_file_is_not_stale(cache_globals, monkeypatch, tmp_path):
    """Sanity: an untouched config file does not trigger a needless reinit."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)

    assert cache_module._is_cache_stale() is False


def test_forward_edit_is_stale(cache_globals, monkeypatch, tmp_path):
    """Sanity: a genuine forward edit is still detected as stale."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)
    recorded_mtime = cfg.stat().st_mtime

    _write_extensions_config(cfg, {"srv1": _server(), "srv2": _server("uvx")})
    newer = recorded_mtime + 100
    os.utime(cfg, (newer, newer))

    assert cache_module._is_cache_stale() is True


def test_same_mtime_same_size_swap_is_stale(cache_globals, monkeypatch, tmp_path):
    """Precise variant of failure mode 1: mtime *and* size both stay unchanged
    (an equal-length server-name swap), so mtime/size alone are indistinguishable
    and only the sha256 content digest can catch the change. Guards the content
    digest itself: a future change that starts short-circuiting the hash
    whenever mtime/size already match a recorded value must not make this test
    pass without actually detecting the swap.
    """
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)
    recorded_mtime = cfg.stat().st_mtime
    recorded_size = cfg.stat().st_size

    _write_extensions_config(cfg, {"srv9": _server()})  # same-length key swap
    os.utime(cfg, (recorded_mtime, recorded_mtime))
    assert cfg.stat().st_mtime == recorded_mtime  # guard: mtime truly unchanged
    assert cfg.stat().st_size == recorded_size  # guard: size truly unchanged too

    assert cache_module._is_cache_stale() is True


def test_config_deleted_after_init_is_not_stale(cache_globals, monkeypatch, tmp_path):
    """Latent edge preserved by design: if the resolved config file is deleted
    entirely after a successful init, ``current_signature`` becomes ``None`` and
    the cache does NOT invalidate — it keeps serving its last-known-good MCP
    tools instead of tearing down into an unconfigured state. This matches the
    pre-fix mtime-only contract, which also returned ``False`` once the file
    could no longer be stat-ed, so it is not a regression introduced by the
    content-signature fix.

    The resolver is monkeypatched to keep pointing at the (now-missing) path,
    isolating ``_is_cache_stale``'s own stat-failure handling from
    ``ExtensionsConfig.resolve_config_path``'s own not-found contract for
    explicit path/env-var configuration, which raises ``FileNotFoundError``
    in that mode (an operator-asserted path going missing is a real
    misconfiguration and must be loud for callers that load the config for
    real use — PR #4275 review, fancyboi999 [P1]). ``_resolve_config_path``
    just above is the narrow exception: it catches that specific
    ``FileNotFoundError`` and treats it as "unconfigured" so this staleness
    check keeps degrading to "not stale" instead of raising — see
    ``test_extensions_config_env_var_missing_file_raises`` in
    ``test_runtime_paths.py`` for the resolver-level raise contract, and
    ``test_config_deleted_after_init_via_real_env_resolution_does_not_raise``
    below for the same scenario this test isolates against, exercised through
    the real resolver instead of a monkeypatch.
    """
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)
    assert cache_module._config_signature is not None  # guard: had a real signature

    cfg.unlink()  # the config file is deleted entirely, not just edited
    monkeypatch.setattr(
        ExtensionsConfig,
        "resolve_config_path",
        classmethod(lambda cls, config_path=None: cfg),
    )

    assert cache_module._is_cache_stale() is False


def test_config_deleted_after_init_via_real_env_resolution_does_not_raise(cache_globals, monkeypatch, tmp_path):
    """End-to-end regression for the explicit-vs-search distinction raised by
    fancyboi999 [P1] on PR #4275: when the extensions config path comes from
    ``DEER_FLOW_EXTENSIONS_CONFIG_PATH`` (exactly how Docker dev/prod point at
    it, per backend/AGENTS.md) and the file is deleted after a successful
    init, ``_is_cache_stale()`` must not raise — even though
    ``ExtensionsConfig.resolve_config_path()`` itself now (again) raises
    ``FileNotFoundError`` for a missing explicit/env-var path, restoring loud
    failure for callers that load the config for real use.

    Unlike ``test_config_deleted_after_init_is_not_stale`` (which monkeypatches
    ``ExtensionsConfig.resolve_config_path`` to isolate ``_is_cache_stale``'s
    own None-handling from the resolver's own contract), this test exercises
    the REAL resolver end to end. ``_resolve_config_path`` in this module is
    the only thing standing between that raise and a crash here: it catches
    ``FileNotFoundError`` locally and returns ``None``, so this hot,
    per-request staleness check keeps degrading to "not stale" (serving
    last-known-good cached tools) instead of propagating uncaught out of
    ``get_cached_mcp_tools()``. Deleting the ``_resolve_config_path`` try/except
    reproduces the original crash this test guards against.
    """
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)  # sets DEER_FLOW_EXTENSIONS_CONFIG_PATH=cfg
    assert cache_module._config_signature is not None  # guard: had a real signature

    cfg.unlink()  # config deleted; env var still points at the now-missing path

    # Must not raise, and must report "not stale" (fail-soft: keep serving the
    # last-known-good MCP tools), matching the deliberate contract in
    # test_config_deleted_after_init_is_not_stale above.
    assert cache_module._is_cache_stale() is False


class TestCrossLoopReinitialization:
    """Regression for #5060: cache initialization must be cross-loop safe."""

    def test_cross_loop_reinit_does_not_raise(self, monkeypatch, tmp_path):
        """Two successive ``asyncio.run()`` calls (each with its own loop) must not crash."""
        saved = {name: getattr(cache_module, name, _MISSING) for name in _TRACKED_GLOBALS}
        try:
            cache_module._mcp_tools_cache = None
            cache_module._cache_initialized = False
            for name in ("_config_path", "_config_signature", "_config_mtime", "_applied_mcp_revision"):
                if hasattr(cache_module, name):
                    setattr(cache_module, name, None)
            cache_module._init_lock = threading.RLock()
            cache_module._init_condition = threading.Condition(cache_module._init_lock)
            cache_module._initializing_generation = None
            cache_module._cache_generation = 0

            cfg = tmp_path / "extensions_config.json"
            _write_extensions_config(cfg, {"srv1": _server()})
            monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

            async def _fake_tools(**_kwargs):
                return []

            _patch_discovery(monkeypatch, _fake_tools)

            asyncio.run(cache_module.initialize_mcp_tools())
            assert cache_module._cache_initialized is True

            cache_module.reset_mcp_tools_cache()
            assert cache_module._cache_initialized is False

            asyncio.run(cache_module.initialize_mcp_tools())
            assert cache_module._cache_initialized is True
        finally:
            for name, value in saved.items():
                if value is _MISSING:
                    if hasattr(cache_module, name):
                        delattr(cache_module, name)
                else:
                    setattr(cache_module, name, value)

    def test_contended_cross_loop_reinit_does_not_raise(self, monkeypatch, tmp_path):
        """Contended initializers in two event loops must not reuse a loop-bound lock."""
        saved = {name: getattr(cache_module, name, _MISSING) for name in _TRACKED_GLOBALS}
        try:
            cache_module._mcp_tools_cache = None
            cache_module._cache_initialized = False
            for name in ("_config_path", "_config_signature", "_config_mtime", "_applied_mcp_revision"):
                if hasattr(cache_module, name):
                    setattr(cache_module, name, None)
            cache_module._init_lock = threading.RLock()
            cache_module._init_condition = threading.Condition(cache_module._init_lock)
            cache_module._initializing_generation = None
            cache_module._cache_generation = 0

            cfg = tmp_path / "extensions_config.json"
            _write_extensions_config(cfg, {"srv1": _server()})
            monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

            calls = 0

            async def _fake_tools(**_kwargs):
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.01)
                return []

            _patch_discovery(monkeypatch, _fake_tools)

            async def _contended_init():
                await asyncio.gather(cache_module.initialize_mcp_tools(), cache_module.initialize_mcp_tools())

            asyncio.run(_contended_init())
            assert cache_module._cache_initialized is True
            assert calls == 1

            cache_module.reset_mcp_tools_cache()
            assert cache_module._cache_initialized is False

            asyncio.run(_contended_init())
            assert cache_module._cache_initialized is True
            assert calls == 2
        finally:
            for name, value in saved.items():
                if value is _MISSING:
                    if hasattr(cache_module, name):
                        delattr(cache_module, name)
                else:
                    setattr(cache_module, name, value)

    def test_get_cached_mcp_tools_reinit_after_invalidation(self, monkeypatch, tmp_path):
        """Gateway path without ``cache_globals`` resetting coordination state — production scenario."""
        saved = {name: getattr(cache_module, name, _MISSING) for name in _TRACKED_GLOBALS}
        try:
            cache_module._mcp_tools_cache = None
            cache_module._cache_initialized = False
            for name in ("_config_path", "_config_signature", "_config_mtime", "_applied_mcp_revision"):
                if hasattr(cache_module, name):
                    setattr(cache_module, name, None)
            cache_module._init_lock = threading.RLock()
            cache_module._init_condition = threading.Condition(cache_module._init_lock)
            cache_module._initializing_generation = None
            cache_module._cache_generation = 0

            cfg = tmp_path / "extensions_config.json"
            _write_extensions_config(cfg, {"srv1": _server()})
            monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

            async def _fake_tools(**_kwargs):
                return []

            _patch_discovery(monkeypatch, _fake_tools)

            result1 = cache_module.get_cached_mcp_tools()
            assert result1 == []
            assert cache_module._cache_initialized is True

            _write_extensions_config(cfg, {"srv1": _server(), "srv2": _server("uvx")})
            cache_module.reset_mcp_tools_cache()

            result2 = cache_module.get_cached_mcp_tools()
            assert result2 == []
            assert cache_module._cache_initialized is True
        finally:
            for name, value in saved.items():
                if value is _MISSING:
                    if hasattr(cache_module, name):
                        delattr(cache_module, name)
                else:
                    setattr(cache_module, name, value)


def test_config_change_during_initialization_discards_stale_tools(cache_globals, monkeypatch, tmp_path):
    """A config rewrite during load must not publish tools loaded from the old config."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"old": _server()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    calls = 0

    async def _fake_tools(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            _write_extensions_config(cfg, {"new": _server("uvx")})
            return ["old-tools"]
        return ["new-tools"]

    _patch_discovery(monkeypatch, _fake_tools)

    first = asyncio.run(cache_module.initialize_mcp_tools())
    assert first == []
    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None

    second = cache_module.get_cached_mcp_tools()
    assert second == ["new-tools"]
    assert cache_module._cache_initialized is True
    assert cache_module._mcp_tools_cache == ["new-tools"]
    assert cache_module._is_cache_stale() is False
    assert calls == 2


def test_config_change_during_initialization_reconciles_in_place_for_same_server(cache_globals, monkeypatch, tmp_path):
    """Discarding a mid-load config change must retire the superseded session.

    A stale load can create a pooled session before ``initialize_mcp_tools``
    notices that the config changed and discards the loaded tools. If the server
    name and scope stay the same while the connection changes, the next load can
    otherwise reuse that old session because ``MCPSessionPool`` keys only by
    ``(server_name, scope_key)``.

    Auto-invalidation keeps the same pool here: only the changed server's binding
    epoch advances, which fences the session created under the superseded
    connection while leaving every other server untouched.
    """
    from deerflow.mcp import session_pool as session_pool_module
    from deerflow.mcp.client import build_server_params
    from deerflow.mcp.session_pool import normalized_connection_fingerprint

    class FakeSession:
        def __init__(self, command: str) -> None:
            self.command = command

        async def initialize(self) -> None:
            return None

    class FakeSessionCm:
        def __init__(self, connection: dict) -> None:
            self.session = FakeSession(connection["command"])

        async def __aenter__(self):
            return self.session

        async def __aexit__(self, *_exc) -> None:
            return None

    # The pool must stay real (its binding epochs are reconciled in place), so
    # replace only the transport that would spawn ``npx``.
    monkeypatch.setattr("langchain_mcp_adapters.sessions.create_session", FakeSessionCm)

    real_reset_session_pool = session_pool_module.reset_session_pool
    real_reset_session_pool()
    old_pool = session_pool_module.get_session_pool()

    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"same": _server("npx")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    calls = 0
    loaded_pools = []
    loaded_sessions = []
    installed_bindings = []

    async def _fake_tools(*, extensions_config, session_pool=None):
        nonlocal calls
        calls += 1
        pool = session_pool if session_pool is not None else session_pool_module.get_session_pool()
        server = extensions_config.mcp_servers["same"]
        connection = build_server_params("same", server)
        binding = pool.ensure_binding("same", normalized_connection_fingerprint(connection), domain="deployment")
        installed_bindings.append(binding)
        session = await pool.get_session("same", "thread-1", connection, binding=binding)
        loaded_pools.append(pool)
        loaded_sessions.append(session)
        if calls == 1:
            _write_extensions_config(cfg, {"same": _server("uvx")})
        return [f"session-{session.command}"]

    _patch_discovery(monkeypatch, _fake_tools)

    try:
        first = asyncio.run(cache_module.initialize_mcp_tools())
        assert first == []
        assert cache_module._cache_initialized is False

        second = cache_module.get_cached_mcp_tools()

        assert second == ["session-uvx"]
        assert loaded_pools[0] is old_pool
        assert loaded_pools[1] is old_pool
        assert loaded_sessions[0] is not loaded_sessions[1]
        assert loaded_sessions[0].command == "npx"
        assert loaded_sessions[1].command == "uvx"
        # The epoch that carried the superseded connection is no longer current.
        assert old_pool._bindings[("deployment", "same")] is not installed_bindings[0]
        assert old_pool._bindings[("deployment", "same")].fingerprint != installed_bindings[0].fingerprint
        assert cache_module._cache_initialized is True
    finally:
        real_reset_session_pool()


def test_superseded_initializer_cannot_seed_replacement_pool(cache_globals, monkeypatch, tmp_path):
    """A superseded initializer must not install its binding into the new pool.

    A claim installs its revision's epochs into the pool it captured, so the
    stale initializer holds a binding on the *retired* pool. The hazard is if it
    re-resolves the singleton after the reset: it would seed the replacement pool
    with the fingerprint it read from the superseded config, and the successor
    initializer would then fail closed on its own pool and never publish again
    until an explicit reset.
    """
    from unittest.mock import AsyncMock

    from deerflow.mcp import session_pool as session_pool_module
    from deerflow.mcp import tools as tools_module
    from deerflow.mcp.session_pool import normalized_connection_fingerprint

    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"A": _server("old-cmd")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    real_get_mcp_tools_by_server = tools_module.get_mcp_tools_by_server

    class FakeClient:
        def __init__(self, connections, **kwargs) -> None:
            self.connections = connections
            self.callbacks = kwargs.get("callbacks") or []
            self.tool_interceptors = kwargs.get("tool_interceptors") or []
            self.tool_name_prefix = kwargs.get("tool_name_prefix", True)

        async def get_tools(self, *, server_name=None):
            return []

    async def _scenario() -> None:
        session_pool_module.reset_session_pool()
        old_pool = session_pool_module.get_session_pool()

        entered = asyncio.Event()
        release = asyncio.Event()

        async def _gated_get_mcp_tools(*args, **kwargs):
            # Gate after the cache prologue so the test can supersede the claim
            # while discovery still holds the config revision it read for G0.
            entered.set()
            await release.wait()
            return await real_get_mcp_tools_by_server(*args, **kwargs)

        monkeypatch.setattr(tools_module, "get_mcp_tools_by_server", _gated_get_mcp_tools)
        monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", AsyncMock(return_value={}))
        monkeypatch.setattr("deerflow.mcp.tools.build_mcp_tool_interceptors", lambda *a, **k: [])
        monkeypatch.setattr("langchain_mcp_adapters.client.MultiServerMCPClient", FakeClient)

        stale = asyncio.create_task(cache_module.initialize_mcp_tools())
        await asyncio.wait_for(entered.wait(), 1)

        _write_extensions_config(cfg, {"A": _server("new-cmd")})
        cache_module.reset_mcp_tools_cache()
        assert old_pool._retired is True
        assert session_pool_module._pool is None

        release.set()
        assert await asyncio.wait_for(stale, 1) == []
        assert cache_module._cache_initialized is False

        # The successor must initialize against a pool the stale claim never
        # touched; poisoning it here previously raised StaleMCPBindingError and
        # left the cache permanently uninitialized.
        assert await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5) == []
        assert cache_module._cache_initialized is True

        new_pool = session_pool_module.get_session_pool()
        assert new_pool is not old_pool
        # The replacement pool holds exactly the successor's own revision; the
        # superseded claim never seeded it with the config it read.
        assert new_pool._bindings[("deployment", "A")].fingerprint == normalized_connection_fingerprint({"transport": "stdio", "command": "new-cmd", "args": []})
        assert set(new_pool._bindings) == {("deployment", "A")}

    try:
        asyncio.run(_scenario())
    finally:
        session_pool_module.reset_session_pool()


def test_reset_mcp_tools_cache_does_not_wait_for_in_flight_initialization(cache_globals, monkeypatch, tmp_path):
    """Event-loop callers can reset cache state without waiting for a slow tool load."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    started = threading.Event()
    finish = threading.Event()

    async def _fake_tools(**_kwargs):
        started.set()
        await asyncio.to_thread(finish.wait)
        return []

    _patch_discovery(monkeypatch, _fake_tools)

    worker = threading.Thread(target=lambda: asyncio.run(cache_module.initialize_mcp_tools()))
    worker.start()
    assert started.wait(timeout=1)

    reset_done = threading.Event()

    def _reset():
        cache_module.reset_mcp_tools_cache()
        reset_done.set()

    reset_thread = threading.Thread(target=_reset)
    reset_thread.start()
    assert reset_done.wait(timeout=1)

    finish.set()
    worker.join(timeout=1)
    reset_thread.join(timeout=1)
    assert not worker.is_alive()
    assert not reset_thread.is_alive()


def test_automatic_stale_invalidation_retires_session_pool_before_reinitializing(cache_globals, monkeypatch, tmp_path):
    """Automatic config-signature invalidation must retire the old session pool.

    ``get_cached_mcp_tools()`` detects runtime edits through ``_is_cache_stale``
    without going through the explicit admin reset endpoint. That automatic path
    must still swap the session-pool singleton before rebuilding tool wrappers;
    otherwise the fresh wrappers can keep reusing sessions created from the old
    connection config.
    """
    from deerflow.mcp import session_pool as session_pool_module

    real_reset_session_pool = session_pool_module.reset_session_pool
    real_reset_session_pool()
    old_pool = session_pool_module.get_session_pool()

    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"old": _server()})
    _initialize_against(monkeypatch, cfg)
    assert cache_module._cache_initialized is True
    assert session_pool_module.get_session_pool() is old_pool

    _write_extensions_config(cfg, {"new": _server("uvx")})
    loaded_pools = []

    async def _fake_tools(**_kwargs):
        loaded_pools.append(session_pool_module.get_session_pool())
        return ["new-tools"]

    _patch_discovery(monkeypatch, _fake_tools)

    try:
        result = cache_module.get_cached_mcp_tools()

        assert result == ["new-tools"]
        # The pool singleton is preserved: automatic invalidation retires only
        # the server whose connection identity changed, not every session.
        assert loaded_pools == [old_pool]
        assert session_pool_module.get_session_pool() is old_pool
        assert cache_module._cache_initialized is True
    finally:
        real_reset_session_pool()


def test_reset_mcp_tools_cache_retires_session_pool_before_releasing_initializers(cache_globals, monkeypatch):
    """A reset must not let fresh tool wrappers publish with the retiring pool."""
    from deerflow.mcp import session_pool as session_pool_module

    real_reset_session_pool = session_pool_module.reset_session_pool
    real_reset_session_pool()
    old_pool = session_pool_module.get_session_pool()

    cache_module._mcp_tools_cache = ["cached-tools"]
    cache_module._cache_initialized = True
    race_results = []
    loaded_pools = []

    async def _fake_tools(**_kwargs):
        loaded_pools.append(session_pool_module.get_session_pool())
        return ["race-tools"]

    def _reset_with_concurrent_initializer():
        # This simulates the old interleaving: a cache waiter starts exactly
        # while reset_mcp_tools_cache() is retiring the session-pool singleton.
        race_results.append(asyncio.run(cache_module.initialize_mcp_tools()))
        return real_reset_session_pool()

    _patch_discovery(monkeypatch, _fake_tools)
    monkeypatch.setattr(session_pool_module, "reset_session_pool", _reset_with_concurrent_initializer)

    try:
        cache_module.reset_mcp_tools_cache()

        # The racing initializer should see the still-valid old cache and avoid
        # rebuilding tools until the pool has been swapped. Pre-fix, cache state
        # was cleared first, so this race loaded and published wrappers against
        # ``old_pool`` just before the singleton was replaced.
        assert race_results == [["cached-tools"]]
        assert loaded_pools == []
        assert cache_module._cache_initialized is False
        assert cache_module._mcp_tools_cache is None
        assert session_pool_module.get_session_pool() is not old_pool
    finally:
        real_reset_session_pool()


def test_cancelled_initializer_releases_generation_claim(cache_globals, monkeypatch, tmp_path):
    """Cancelling the owner task must not strand waiters on its generation claim."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _fake_tools(**_kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return []

    _patch_discovery(monkeypatch, _fake_tools)

    async def _cancel_and_retry():
        owner = asyncio.create_task(cache_module.initialize_mcp_tools())
        await asyncio.wait_for(started.wait(), timeout=1)
        owner.cancel()

        with pytest.raises(asyncio.CancelledError):
            await owner

        assert cache_module._initializing_generation is None
        assert cache_module._cache_initialized is False

        release.set()
        result = await asyncio.wait_for(cache_module.initialize_mcp_tools(), timeout=1)
        assert result == []

    asyncio.run(_cancel_and_retry())
    assert cache_module._cache_initialized is True
    assert cache_module._initializing_generation is None
    assert calls == 2


# ---------------------------------------------------------------------------
# Effective-MCP-config invalidation
#
# ``extensions_config.json`` carries both ``mcpServers`` and ``skills``, and the
# cache signature covers the whole file. Before this fix any skill edit closed
# every pooled MCP session even though no MCP server changed. These tests pin
# the narrowed contract: only the effective MCP slice may retire MCP state.
# ---------------------------------------------------------------------------


def test_skills_only_change_keeps_tools_and_pool(cache_globals, monkeypatch, tmp_path):
    """Toggling a skill must not rebuild tools, replace the pool, or close sessions."""
    from deerflow.mcp.session_pool import get_session_pool, reset_session_pool

    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-a": {"enabled": True}})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    sentinel_tool = object()

    async def _fake_get_mcp_tools(**_kwargs):
        return [sentinel_tool]

    _patch_discovery(monkeypatch, _fake_get_mcp_tools)
    asyncio.run(cache_module.initialize_mcp_tools())

    old_pool = get_session_pool()
    closed: list[bool] = []
    monkeypatch.setattr(old_pool, "close_all_sync", lambda: closed.append(True))

    try:
        _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-a": {"enabled": False}})

        assert cache_module.get_cached_mcp_tools() == [sentinel_tool]
        assert cache_module._mcp_tools_cache == [sentinel_tool]
        assert get_session_pool() is old_pool
        assert closed == []
        assert cache_module._config_signature == get_config_signature(cfg)
    finally:
        reset_session_pool()


def test_same_mtime_same_size_skills_only_change_is_not_stale(cache_globals, monkeypatch, tmp_path):
    """A skills-only edit that hides behind mtime+size still updates the checked signature."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-a": {"enabled": True}})
    _initialize_against(monkeypatch, cfg)
    recorded_mtime = cfg.stat().st_mtime
    recorded_size = cfg.stat().st_size

    _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-b": {"enabled": True}})
    os.utime(cfg, (recorded_mtime, recorded_mtime))
    assert cfg.stat().st_mtime == recorded_mtime
    assert cfg.stat().st_size == recorded_size

    assert cache_module._is_cache_stale() is False
    assert cache_module._config_signature == get_config_signature(cfg)


def test_mcp_connection_change_is_still_stale(cache_globals, monkeypatch, tmp_path):
    """A real MCP change must keep retiring the cache (no over-narrowing)."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)

    _write_extensions_config(cfg, {"srv1": _server("uvx")})

    assert cache_module._is_cache_stale() is True


def test_mcp_interceptors_change_is_still_stale(cache_globals, monkeypatch, tmp_path):
    """A global mcpInterceptors change must keep retiring the cache."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()}, interceptors=["pkg.a:build"])
    _initialize_against(monkeypatch, cfg)

    _write_extensions_config(cfg, {"srv1": _server()}, interceptors=["pkg.b:build"])

    assert cache_module._is_cache_stale() is True


def test_explicit_reset_still_clears_after_skills_only_change(cache_globals, monkeypatch, tmp_path):
    """The semantic comparison must never suppress an explicit global reset."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-a": {"enabled": True}})
    _initialize_against(monkeypatch, cfg)
    _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-a": {"enabled": False}})
    assert cache_module.get_cached_mcp_tools() == []

    cache_module.reset_mcp_tools_cache()

    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None
    assert cache_module._mcp_config_snapshot is None


def _write_remote_cache_reset_marker(config_path: Path, generation: str) -> Path:
    """Simulate a reset published by another Gateway worker."""
    marker_path = cache_module._cache_reset_marker_path(config_path)
    atomic_write_extensions_config(
        marker_path,
        {"version": 1, "generation": generation},
    )
    return marker_path


def test_initialization_records_existing_shared_reset_marker(cache_globals, monkeypatch, tmp_path):
    """A restarted worker adopts the current generation without a needless reset."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    marker_path = _write_remote_cache_reset_marker(cfg, "before-worker-start")

    _initialize_against(monkeypatch, cfg)

    assert cache_module._cache_reset_marker_state == (str(marker_path), get_config_signature(marker_path))
    assert cache_module._is_cache_stale() is False


def test_remote_shared_reset_marker_invalidates_unchanged_mcp_config(cache_globals, monkeypatch, tmp_path):
    """A reset in another worker retires tools even when config bytes did not change."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)
    assert cache_module._is_cache_stale() is False

    _write_remote_cache_reset_marker(cfg, "remote-worker-reset")

    assert cache_module._is_cache_stale() is True


def test_same_shared_reset_generation_is_a_noop(cache_globals, monkeypatch, tmp_path):
    """Repeated cache reads do not retire tools again for an observed generation."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _write_remote_cache_reset_marker(cfg, "stable-generation")
    _initialize_against(monkeypatch, cfg)

    assert cache_module._is_cache_stale() is False
    assert cache_module._is_cache_stale() is False


def test_rotation_to_an_identical_config_rebuilds_cached_tools(cache_globals, monkeypatch, tmp_path):
    retired, live = (tmp_path / name for name in ("retired.json", "live.json"))
    _write_extensions_config(retired, {"srv1": _server()})
    live.write_bytes(retired.read_bytes())
    stat = retired.stat()
    os.utime(live, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert get_config_signature(retired) == get_config_signature(live)
    configured = tmp_path / "extensions_config.json"
    symlink_or_skip(configured, retired)
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(configured))
    catalogs = iter((["previous-catalog"], ["updated-catalog"]))

    async def discover(**_kwargs):
        return next(catalogs)

    _patch_discovery(monkeypatch, discover)
    assert cache_module.get_cached_mcp_tools() == ["previous-catalog"]
    cache_module.MCP_CACHE_RESET_MARKER.publish(configured)
    staged = tmp_path / "staged.json"
    symlink_or_skip(staged, live)
    staged.replace(configured)
    assert cache_module.MCP_CACHE_RESET_MARKER.current_signature(configured) is None
    assert cache_module.get_cached_mcp_tools() == ["updated-catalog"]
    assert cache_module.get_cached_mcp_tools() == ["updated-catalog"]


def test_shared_reset_during_initialization_discards_stale_tools(cache_globals, monkeypatch, tmp_path):
    """A remote reset fences discovery that started under the previous generation."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    async def _fake_tools(**_kwargs):
        _write_remote_cache_reset_marker(cfg, "changed-during-discovery")
        return ["stale-tools"]

    _patch_discovery(monkeypatch, _fake_tools)

    result = asyncio.run(cache_module.initialize_mcp_tools())

    assert result == []
    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None


def test_publish_shared_reset_changes_marker_and_resets_local_cache(cache_globals, monkeypatch, tmp_path):
    """Each admin reset publishes a fresh durable generation before local retirement."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    local_resets: list[bool] = []
    monkeypatch.setattr(cache_module, "reset_mcp_tools_cache", lambda: local_resets.append(True))

    first = cache_module.publish_mcp_tools_cache_reset()
    marker_path = cache_module._cache_reset_marker_path(cfg)
    first_signature = get_config_signature(marker_path)
    second = cache_module.publish_mcp_tools_cache_reset()
    second_signature = get_config_signature(marker_path)

    assert first is not None
    assert second is not None
    assert first != second
    assert first_signature != second_signature
    assert local_resets == [True, True]
    assert not list(tmp_path.glob(f".{marker_path.name}.*.tmp"))


def test_malformed_config_is_still_stale(cache_globals, monkeypatch, tmp_path):
    """An unreadable config must never be mistaken for a skills-only no-op."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)

    cfg.write_text("{not json", encoding="utf-8")

    assert cache_module._is_cache_stale() is True


def test_refresh_is_noop_before_initialization(cache_globals, monkeypatch):
    """Deployments that never initialized MCP pay no config-hashing cost."""
    calls: list[str] = []
    monkeypatch.setattr(
        cache_module,
        "_current_config_state",
        lambda: calls.append("checked") or (None, None),
    )

    assert cache_module.refresh_mcp_cache_if_active() is False
    assert calls == []


def test_refresh_retires_cache_when_last_server_is_disabled(cache_globals, monkeypatch, tmp_path):
    """Disabling the last server converges the cache without swapping the pool."""
    from deerflow.mcp.session_pool import get_session_pool, reset_session_pool

    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)

    old_pool = get_session_pool()
    closed: list[bool] = []
    monkeypatch.setattr(old_pool, "close_all_sync", lambda: closed.append(True))
    _write_extensions_config(cfg, {})

    try:
        assert cache_module.refresh_mcp_cache_if_active() is True
        assert cache_module._cache_initialized is False
        assert cache_module._mcp_tools_cache is None
        assert cache_module._mcp_config_snapshot is None
        # The pool singleton and every other binding stay alive; the last
        # deployment stdio server is the only one tombstoned.
        assert get_session_pool() is old_pool
        assert closed == []
        assert old_pool._bindings[("deployment", "srv1")].fingerprint is None
    finally:
        reset_session_pool()


def test_refresh_keeps_cache_when_only_skills_changed(cache_globals, monkeypatch, tmp_path):
    """The lightweight refresh path honours the effective-MCP comparison."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-a": {"enabled": True}})
    _initialize_against(monkeypatch, cfg)

    _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-a": {"enabled": False}})

    assert cache_module.refresh_mcp_cache_if_active() is False
    assert cache_module._cache_initialized is True


def test_skills_only_change_during_initialization_publishes_loaded_tools(cache_globals, monkeypatch, tmp_path):
    """A skills-only edit during tool discovery must not force a needless rebuild."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-a": {"enabled": True}})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    calls = 0

    async def _fake_tools(**_kwargs):
        nonlocal calls
        calls += 1
        _write_extensions_config(cfg, {"srv1": _server()}, skills={"skill-a": {"enabled": False}})
        return ["loaded-tools"]

    _patch_discovery(monkeypatch, _fake_tools)

    result = asyncio.run(cache_module.initialize_mcp_tools())

    assert result == ["loaded-tools"]
    assert cache_module._cache_initialized is True
    assert cache_module._mcp_tools_cache == ["loaded-tools"]
    assert calls == 1


def test_refresh_during_initialization_discards_stale_publish(cache_globals, monkeypatch, tmp_path):
    """Disabling the last server while discovery is in flight must void the result."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    started = threading.Event()
    release = threading.Event()

    async def _fake_tools(**_kwargs):
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return ["stale-tools"]

    _patch_discovery(monkeypatch, _fake_tools)

    async def _run():
        owner = asyncio.create_task(cache_module.initialize_mcp_tools())
        while not started.is_set():
            await asyncio.sleep(0.01)
        _write_extensions_config(cfg, {})
        assert cache_module.refresh_mcp_cache_if_active() is True
        release.set()
        return await asyncio.wait_for(owner, timeout=2)

    assert asyncio.run(_run()) == []
    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None


def test_initialization_without_a_readable_snapshot_discards_result(cache_globals, monkeypatch, tmp_path):
    """Never publish tools that cannot be tied to a parsed MCP snapshot."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    async def _fake_get_mcp_tools(**_kwargs):
        return ["loaded-tools"]

    _patch_discovery(monkeypatch, _fake_get_mcp_tools)
    monkeypatch.setattr(cache_module, "_read_stable_mcp_revision", lambda path, signature: None)

    result = asyncio.run(cache_module.initialize_mcp_tools())

    assert result == []
    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None


def test_parse_failure_log_does_not_leak_resolved_credentials(cache_globals, monkeypatch, tmp_path, caplog):
    """A malformed config must not echo resolved $VAR secrets into the log."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)

    monkeypatch.setenv("MCP_SECRET", "TOPSECRET123")
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "srv1": {"enabled": True, "type": "stdio", "command": "npx", "headers": "$MCP_SECRET"},
                },
                "skills": {},
            }
        ),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        assert cache_module._is_cache_stale() is True

    assert "TOPSECRET123" not in caplog.text


def test_equivalent_transport_alias_spellings_are_not_stale(cache_globals, monkeypatch, tmp_path):
    """``type=stdio`` and ``transport=stdio`` describe the same connection."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": {"enabled": True, "type": "stdio", "command": "npx"}})
    _initialize_against(monkeypatch, cfg)

    _write_extensions_config(cfg, {"srv1": {"enabled": True, "transport": "stdio", "command": "npx"}})

    assert cache_module._is_cache_stale() is False


def test_initialization_hands_the_snapshotted_config_to_discovery(cache_globals, monkeypatch, tmp_path):
    """Discovery must use the exact revision the cache snapshotted, not re-read."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server("npx")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    from deerflow.mcp import session_pool as session_pool_module

    seen: dict[str, object] = {}
    claimed_pool = session_pool_module.get_session_pool()

    async def _fake_tools(*, extensions_config, session_pool=None):
        seen["command"] = extensions_config.mcp_servers["srv1"].command
        # Discovery must run against the pool this generation captured, never a
        # singleton re-resolved after the claim.
        seen["pool"] = session_pool
        # A transient flip to Y and back to X must not invalidate X-built tools.
        _write_extensions_config(cfg, {"srv1": _server("uvx")})
        _write_extensions_config(cfg, {"srv1": _server("npx")})
        return ["loaded-tools"]

    _patch_discovery(monkeypatch, _fake_tools)

    result = asyncio.run(cache_module.initialize_mcp_tools())

    assert seen["command"] == "npx"
    assert seen["pool"] is claimed_pool
    assert result == ["loaded-tools"]
    assert cache_module._cache_initialized is True
    assert cache_module._mcp_config_snapshot is not None


def test_config_appearing_after_unconfigured_init_is_stale(cache_globals, monkeypatch, tmp_path):
    """A config that appears after an unconfigured init must be picked up."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})

    state: dict[str, object] = {"path": None}
    monkeypatch.setattr(
        ExtensionsConfig,
        "resolve_config_path",
        classmethod(lambda cls, config_path=None: state["path"]),
    )

    async def _fake_get_mcp_tools(**_kwargs):
        return []

    _patch_discovery(monkeypatch, _fake_get_mcp_tools)
    asyncio.run(cache_module.initialize_mcp_tools())

    assert cache_module._cache_initialized is True
    assert cache_module._config_signature is None
    assert cache_module._initialized_without_config is True

    state["path"] = cfg

    assert cache_module._is_cache_stale() is True


def test_initialization_with_unreadable_post_signature_discards_result(cache_globals, monkeypatch, tmp_path):
    """A resolved path with an unreadable signature must not publish an unpinned cache."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    async def _fake_get_mcp_tools(**_kwargs):
        return ["loaded-tools"]

    _patch_discovery(monkeypatch, _fake_get_mcp_tools)
    monkeypatch.setattr(cache_module, "_current_config_state", lambda: (cfg, None))

    result = asyncio.run(cache_module.initialize_mcp_tools())

    assert result == []
    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None


def test_lazy_init_does_not_leak_credentials_on_malformed_config(cache_globals, monkeypatch, tmp_path, caplog):
    """Lazy init must not echo resolved secrets when the config is malformed."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("MCP_SECRET", "TOPSECRET123")

    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "srv1": {"enabled": True, "type": "stdio", "command": "npx", "headers": "$MCP_SECRET"},
                },
                "skills": {},
            }
        ),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        assert cache_module.get_cached_mcp_tools() == []

    assert "TOPSECRET123" not in caplog.text


def _assert_cache_survives_edit(monkeypatch, cfg, sentinel, rewrite):
    """Initialize with *sentinel*, apply *rewrite*, and prove nothing was retired."""
    from deerflow.mcp.session_pool import get_session_pool, reset_session_pool

    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    async def _fake_get_mcp_tools(**_kwargs):
        return [sentinel]

    _patch_discovery(monkeypatch, _fake_get_mcp_tools)
    asyncio.run(cache_module.initialize_mcp_tools())

    old_pool = get_session_pool()
    closed: list[bool] = []
    monkeypatch.setattr(old_pool, "close_all_sync", lambda: closed.append(True))
    try:
        rewrite()
        assert cache_module.get_cached_mcp_tools() == [sentinel]
        assert cache_module._mcp_tools_cache == [sentinel]
        assert get_session_pool() is old_pool
        assert closed == []
    finally:
        reset_session_pool()


def test_string_and_single_element_interceptor_list_are_equivalent(cache_globals, monkeypatch, tmp_path):
    """A bare string and its single-element list select the same interceptor chain."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()}, interceptors="pkg.interceptor:build")
    sentinel = object()
    _assert_cache_survives_edit(
        monkeypatch,
        cfg,
        sentinel,
        lambda: _write_extensions_config(cfg, {"srv1": _server()}, interceptors=["pkg.interceptor:build"]),
    )


def test_missing_and_empty_interceptors_are_equivalent(cache_globals, monkeypatch, tmp_path):
    """An absent key and an empty list both select no custom interceptors."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    sentinel = object()
    _assert_cache_survives_edit(
        monkeypatch,
        cfg,
        sentinel,
        lambda: _write_extensions_config(cfg, {"srv1": _server()}, interceptors=[]),
    )


def test_interceptor_order_change_is_still_stale(cache_globals, monkeypatch, tmp_path):
    """Order is part of the effective chain and must keep retiring the cache."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()}, interceptors=["a:build", "b:build"])
    _initialize_against(monkeypatch, cfg)

    _write_extensions_config(cfg, {"srv1": _server()}, interceptors=["b:build", "a:build"])

    assert cache_module._is_cache_stale() is True


def test_path_switch_with_equivalent_mcp_config_keeps_tools_and_pool(cache_globals, monkeypatch, tmp_path):
    """Switching to a file whose MCP slice is identical must not retire sessions."""
    from deerflow.mcp.session_pool import get_session_pool, reset_session_pool

    cfg_a = tmp_path / "a_extensions_config.json"
    cfg_b = tmp_path / "b_extensions_config.json"
    _write_extensions_config(cfg_a, {"srv1": _server()}, skills={"skill-a": {"enabled": True}})
    _write_extensions_config(cfg_b, {"srv1": _server()}, skills={"skill-a": {"enabled": False}})

    state: dict[str, object] = {"path": cfg_a}
    monkeypatch.setattr(
        ExtensionsConfig,
        "resolve_config_path",
        classmethod(lambda cls, config_path=None: state["path"]),
    )

    sentinel = object()

    async def _fake_get_mcp_tools(**_kwargs):
        return [sentinel]

    _patch_discovery(monkeypatch, _fake_get_mcp_tools)
    asyncio.run(cache_module.initialize_mcp_tools())

    old_pool = get_session_pool()
    closed: list[bool] = []
    monkeypatch.setattr(old_pool, "close_all_sync", lambda: closed.append(True))
    try:
        state["path"] = cfg_b

        assert cache_module.get_cached_mcp_tools() == [sentinel]
        assert get_session_pool() is old_pool
        assert closed == []
        assert cache_module._config_path == cfg_b
        assert cache_module._config_signature == get_config_signature(cfg_b)
    finally:
        reset_session_pool()


def test_path_switch_with_different_mcp_config_is_still_stale(cache_globals, monkeypatch, tmp_path):
    """A path switch to a file with a different MCP slice keeps the global reset."""
    cfg_a = tmp_path / "a_extensions_config.json"
    cfg_b = tmp_path / "b_extensions_config.json"
    _write_extensions_config(cfg_a, {"srv1": _server("npx")})
    _write_extensions_config(cfg_b, {"srv1": _server("uvx")})

    state: dict[str, object] = {"path": cfg_a}
    monkeypatch.setattr(
        ExtensionsConfig,
        "resolve_config_path",
        classmethod(lambda cls, config_path=None: state["path"]),
    )
    _initialize_against(monkeypatch, cfg_a)

    state["path"] = cfg_b

    assert cache_module._is_cache_stale() is True


def test_unverifiable_signature_is_not_treated_as_stable(cache_globals, monkeypatch, tmp_path):
    """A signature without a sha256 digest must never be published as stable."""
    cfg = tmp_path / "extensions_config.json"
    _write_extensions_config(cfg, {"srv1": _server()})
    _initialize_against(monkeypatch, cfg)

    real = cache_module._get_config_signature

    def _no_digest(path):
        signature = real(path)
        return None if signature is None else (signature[0], signature[1], None)

    monkeypatch.setattr(cache_module, "_get_config_signature", _no_digest)
    incomplete = _no_digest(cfg)
    assert incomplete is not None and incomplete[2] is None

    assert cache_module._read_stable_mcp_snapshot(cfg, incomplete) is None
    assert cache_module._is_cache_stale() is True


class TestLazyInitializationFailure:
    """``get_cached_mcp_tools()`` must run discovery exactly once per call.

    The ``except RuntimeError`` fallback exists for ``asyncio.get_event_loop()``
    raising when no loop is set (non-main thread, or Python 3.14+). It must not
    also catch a ``RuntimeError`` raised *by* ``initialize_mcp_tools()`` itself —
    ``McpTaskConfigurationError`` is one, and it is deliberately re-raised by
    ``get_mcp_tools`` — because the fallback then re-runs a full discovery pass
    (respawning every stdio server, re-fetching OAuth tokens) before giving up.
    """

    @staticmethod
    def _install_failing_discovery(monkeypatch, tmp_path: Path) -> list[str]:
        cfg = tmp_path / "extensions_config.json"
        _write_extensions_config(cfg, {"srv1": _server()})
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
        calls: list[str] = []

        async def _fake_tools(**_kwargs):
            calls.append(threading.current_thread().name)
            raise RuntimeError("discovery failed")

        _patch_discovery(monkeypatch, _fake_tools)
        return calls

    def test_runtime_error_from_discovery_without_running_loop_runs_once(self, cache_globals, monkeypatch, tmp_path, caplog):
        calls = self._install_failing_discovery(monkeypatch, tmp_path)

        with caplog.at_level("ERROR", logger="deerflow.mcp.cache"):
            assert cache_module.get_cached_mcp_tools() == []

        assert calls == [threading.current_thread().name]
        assert cache_module._cache_initialized is False
        logged = [record for record in caplog.records if record.name == "deerflow.mcp.cache" and record.levelname == "ERROR"]
        assert len(logged) == 1
        # The failure must be attributed to the discovery error by type, never to
        # a misleading asyncio loop error -- and the raw message is deliberately
        # not emitted because it can carry resolved credentials.
        assert "RuntimeError" in logged[0].getMessage()
        assert "discovery failed" not in logged[0].getMessage()

    def test_runtime_error_from_discovery_inside_running_loop_runs_once(self, cache_globals, monkeypatch, tmp_path, caplog):
        calls = self._install_failing_discovery(monkeypatch, tmp_path)

        async def _call_from_running_loop():
            return cache_module.get_cached_mcp_tools()

        with caplog.at_level("ERROR", logger="deerflow.mcp.cache"):
            assert asyncio.run(_call_from_running_loop()) == []

        assert len(calls) == 1
        assert cache_module._cache_initialized is False
        # The logged failure must be the discovery error, not a misleading
        # "asyncio.run() cannot be called from a running event loop".
        logged = [record for record in caplog.records if record.name == "deerflow.mcp.cache" and record.levelname == "ERROR"]
        assert len(logged) == 1
        # The failure must be attributed to the discovery error by type, never to
        # a misleading asyncio loop error -- and the raw message is deliberately
        # not emitted because it can carry resolved credentials.
        assert "RuntimeError" in logged[0].getMessage()
        assert "discovery failed" not in logged[0].getMessage()

    def test_thread_without_event_loop_still_initializes_once(self, cache_globals, monkeypatch, tmp_path):
        """The no-loop fallback stays intact: a worker thread with no loop set initializes via ``asyncio.run``."""
        cfg = tmp_path / "extensions_config.json"
        _write_extensions_config(cfg, {"srv1": _server()})
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
        calls: list[str] = []

        async def _fake_tools(**_kwargs):
            calls.append(threading.current_thread().name)
            return []

        _patch_discovery(monkeypatch, _fake_tools)
        outcome: dict[str, object] = {}

        def _worker():
            # ``Thread.join`` does not propagate exceptions: capture them so a
            # regression surfaces its real traceback instead of a bare KeyError.
            try:
                with pytest.raises(RuntimeError):
                    asyncio.get_event_loop()
                outcome["result"] = cache_module.get_cached_mcp_tools()
            except BaseException:
                outcome["error"] = sys.exc_info()

        worker = threading.Thread(target=_worker, name="mcp-no-loop-worker")
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive()
        if "error" in outcome:
            _, exc, tb = outcome["error"]
            raise exc.with_traceback(tb)

        assert outcome["result"] == []
        assert len(calls) == 1
        assert cache_module._cache_initialized is True

    def test_closed_current_loop_falls_back_to_fresh_loop(self, cache_globals, monkeypatch, tmp_path):
        """A closed loop left as the current loop must not be driven; fall back to ``asyncio.run``."""
        cfg = tmp_path / "extensions_config.json"
        _write_extensions_config(cfg, {"srv1": _server()})
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
        calls: list[str] = []

        async def _fake_tools(**_kwargs):
            calls.append(threading.current_thread().name)
            return []

        _patch_discovery(monkeypatch, _fake_tools)
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        asyncio.set_event_loop(closed_loop)
        try:
            assert cache_module.get_cached_mcp_tools() == []
        finally:
            asyncio.set_event_loop(None)

        assert len(calls) == 1
        assert cache_module._cache_initialized is True


def test_failed_task_server_discovery_publishes_healthy_tools_once(cache_globals, monkeypatch, tmp_path):
    """An unreachable task-enabled server must not leave the cache uninitialized."""
    from langchain_core.tools import StructuredTool

    cfg = tmp_path / "extensions_config.json"
    toolset = {"name": "reports", "submit_tool": "submit_report", "status_tool": "get_report_status", "cancel_tool": "cancel_report"}
    _write_extensions_config(
        cfg,
        {
            "healthy": {"type": "http", "url": "http://healthy.invalid/mcp"},
            "reports": {"type": "http", "url": "http://reports.invalid/mcp", "task_toolsets": [toolset]},
        },
    )
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    discovered: list[str] = []

    class FakeClient:
        def __init__(self, connections, *, callbacks=None, tool_interceptors=None, tool_name_prefix=False):
            self.callbacks = callbacks
            self.tool_interceptors = tool_interceptors or []

        async def get_tools(self, *, server_name=None):
            discovered.append(server_name)
            if server_name == "reports":
                raise ConnectionError("reports is down")
            return [StructuredTool.from_function(lambda: "ok", name="healthy_search", description="search")]

    monkeypatch.setattr("langchain_mcp_adapters.client.MultiServerMCPClient", FakeClient)

    first = cache_module.get_cached_mcp_tools()
    second = cache_module.get_cached_mcp_tools()

    assert [tool.name for tool in first] == ["healthy_search"]
    assert second == first
    assert cache_module._cache_initialized is True
    assert sorted(discovered) == ["healthy", "reports"]
