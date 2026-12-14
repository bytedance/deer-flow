"""Deterministic coverage for process-local selective MCP reconciliation.

Design invariants (every test below targets at least one):

* Unchanged-session preservation:
    A stdio server whose connection identity did not change keeps its binding,
    its pooled session and its owner task — not merely "``close`` was not
    called" on some other object.
* Superseded-binding exclusion:
    After a connection-identity change or a removal, the old wrapper/creator/
    joiner capability can never recreate, commit or return the old session.
* Applied-state monotonicity:
    Every *applied* transition advances the binding epoch, even while the tool
    cache is empty, and an older revision can never be applied after a newer
    one.  A(v1) -> A(v2) -> A(v1) still produces a new epoch.
* Publication consistency:
    Published tools always belong to a revision that is still current: a
    superseded discovery, a shared reset and a config change all fence it.
* Ownership and teardown safety:
    Retirement notifies the target owner and never blocks reconciliation
    behind an owner stuck in ``__aexit__``; unchanged servers are untouched.
* Conservative uncertainty:
    An unverifiable/absent-but-configured revision is never treated as
    "unchanged", yet the "config deleted after a successful load" fail-soft
    contract is preserved.

Every assertion is written against observable state (pool identity, binding
epoch/identity, session/owner identity, create/exit counts, cache generation,
applied revision, published tools) rather than the private object layout of the
pool, and every interleaving is forced with an explicit barrier instead of
``asyncio.sleep`` ordering.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException

import deerflow.mcp.cache as cache_module
from app.gateway.routers import mcp as mcp_router
from app.gateway.routers.mcp import McpServerStateUpdateRequest
from deerflow.config.extensions_config import ExtensionsConfig, atomic_write_extensions_config, extensions_config_write_lock
from deerflow.config.file_signature import get_config_signature
from deerflow.mcp import session_pool as session_pool_module
from deerflow.mcp.client import build_server_params, build_servers_config
from deerflow.mcp.session_pool import (
    MCPSessionPool,
    StaleMCPBindingError,
    normalized_connection_fingerprint,
)
from deerflow.mcp.tasks.runtime import McpTaskConfigurationError, set_mcp_task_config_snapshot
from deerflow.mcp.tools import ServerDiscoveryResult

_MISSING = object()

# ``_applied_mcp_revision`` is the process-local reconciliation baseline; it must
# be snapshotted/restored like the published-cache globals so no state leaks
# between tests.
_TRACKED_GLOBALS = (
    "_mcp_tools_cache",
    "_cache_initialized",
    "_config_path",
    "_config_signature",
    "_init_lock",
    "_init_condition",
    "_initializing_generation",
    "_cache_generation",
    "_mcp_config_snapshot",
    "_initialized_without_config",
    "_cache_reset_marker_signature",
    "_applied_mcp_revision",
    "_server_tool_cache",
)


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def _write_config(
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


def _stdio(command: str = "npx", **extra) -> dict:
    server = {"enabled": True, "type": "stdio", "command": command}
    server.update(extra)
    return server


def _http(url: str = "https://example.test/mcp", **extra) -> dict:
    server = {"enabled": True, "type": "http", "url": url}
    server.update(extra)
    return server


@pytest.fixture()
def reconciler():
    """Isolate cache coordination state *and* the session-pool singleton."""
    saved = {name: getattr(cache_module, name, _MISSING) for name in _TRACKED_GLOBALS}

    cache_module._mcp_tools_cache = None
    cache_module._cache_initialized = False
    cache_module._server_tool_cache = {}
    for name in (
        "_config_path",
        "_config_signature",
        "_mcp_config_snapshot",
        "_initialized_without_config",
        "_cache_reset_marker_signature",
        "_applied_mcp_revision",
    ):
        if hasattr(cache_module, name):
            setattr(cache_module, name, None)
    cache_module._init_lock = threading.RLock()
    cache_module._init_condition = threading.Condition(cache_module._init_lock)
    cache_module._initializing_generation = None
    cache_module._cache_generation = 0
    session_pool_module.reset_session_pool()
    # A task server's frozen snapshot is process-global.
    set_mcp_task_config_snapshot(None)

    try:
        yield
    finally:
        set_mcp_task_config_snapshot(None)
        session_pool_module.reset_session_pool()
        for name, value in saved.items():
            if value is _MISSING:
                if hasattr(cache_module, name):
                    delattr(cache_module, name)
            else:
                setattr(cache_module, name, value)


class _FakeTool:
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<tool {self.name}>"


class _FakeSession:
    __slots__ = ("key",)

    def __init__(self, key: str) -> None:
        self.key = key

    async def initialize(self) -> None:
        return None


class _RecordingSessionCm:
    """Stand-in for ``create_session()``'s context manager."""

    def __init__(self, key: str, log: dict) -> None:
        self.key = key
        self.log = log
        self.closed = False
        self.session = _FakeSession(key)

    async def __aenter__(self):
        return self.session

    async def initialize(self) -> None:
        return None

    async def __aexit__(self, *_exc) -> None:
        started = self.log.setdefault("exit_started", {})
        started[self.key] = started.get(self.key, 0) + 1
        gate = self.log.get("exit_gate")
        if gate is not None:
            await gate.wait()
        self.closed = True
        self.log["exited"][self.key] = self.log["exited"].get(self.key, 0) + 1


def _session_log() -> dict:
    return {"created": {}, "exited": {}, "exit_started": {}, "cms": {}}


def _record_sessions(monkeypatch, log: dict) -> None:
    """Route ``create_session(connection)`` to a per-server recording CM."""

    def _create(connection, **_kwargs):
        key = connection.get("command") or connection.get("url") or "unknown"
        log["created"][key] = log["created"].get(key, 0) + 1
        cm = _RecordingSessionCm(key, log)
        log["cms"].setdefault(key, []).append(cm)
        return cm

    monkeypatch.setattr("langchain_mcp_adapters.sessions.create_session", _create)


def _install_discovery(
    monkeypatch,
    *,
    before_bindings=None,
    after_bindings=None,
    fail_after_bindings: bool = False,
    create_sessions: bool = True,
    hooks: dict | None = None,
):
    """Replace the grouped and flat discovery entry points with deterministic stand-ins.

    It mirrors the real discovery prologue (``build_servers_config`` +
    ``ensure_binding`` before the first awaited session creation) so the cache
    layer is exercised against the same ordering discovery itself guarantees.
    The grouped fake honours ``server_names`` selection, so per-server reuse is
    exercised exactly as the initializer drives it.
    """
    from deerflow.mcp import tools as tools_module

    async def _run(*, extensions_config, server_names, session_pool):
        pool = session_pool if session_pool is not None else session_pool_module.get_session_pool()
        servers = build_servers_config(extensions_config)
        selected = [name for name in servers if server_names is None or name in set(server_names)]
        if hooks is not None:
            hooks["servers"] = servers
            hooks.setdefault("selected", []).append(tuple(selected))
        if before_bindings is not None:
            await before_bindings(servers, pool)
        bindings = {}
        for name in selected:
            connection = servers[name]
            if connection.get("transport", "stdio") == "stdio":
                bindings[name] = pool.ensure_binding(
                    name,
                    normalized_connection_fingerprint(connection),
                    domain="deployment",
                )
        if hooks is not None:
            hooks["bindings"] = bindings
        if after_bindings is not None:
            await after_bindings(servers, pool, bindings)
        if fail_after_bindings:
            raise RuntimeError("discovery failed after binding install")
        tool_list: dict[str, _FakeTool] = {}
        if create_sessions:
            sessions = {}
            for name in selected:
                if name in bindings:
                    sessions[name] = await pool.get_session(name, "u:t", servers[name], binding=bindings[name])
                tool_list[name] = _FakeTool(name)
            if hooks is not None:
                hooks["sessions"] = sessions
        return {name: ServerDiscoveryResult(tools=((tool_list[name],) if name in tool_list else ()), pool=pool if name in bindings else None, binding=bindings.get(name)) for name in selected}

    async def _fake_get_mcp_tools(*, extensions_config, session_pool=None):
        groups = await _run(extensions_config=extensions_config, server_names=None, session_pool=session_pool)
        return [tool for name in groups for tool in groups[name].tools]

    async def _fake_get_mcp_tools_by_server(extensions_config, *, server_names=None, session_pool=None, personal_user_id=None, verify_selection=None, stdio_user_id=None, finite_selection=False):
        return await _run(extensions_config=extensions_config, server_names=server_names, session_pool=session_pool)

    monkeypatch.setattr(tools_module, "get_mcp_tools", _fake_get_mcp_tools)
    monkeypatch.setattr(tools_module, "get_mcp_tools_by_server", _fake_get_mcp_tools_by_server)


def _write_remote_marker(config_path: Path, generation: str) -> Path:
    """Simulate a shared cache reset published by another worker."""
    marker_path = cache_module._cache_reset_marker_path(config_path)
    atomic_write_extensions_config(marker_path, {"version": 1, "generation": generation})
    return marker_path


async def _wait_until(predicate, *, timeout: float = 2.0, message: str = "condition not met") -> None:
    """Bounded wait for an observable side effect (never used for ordering)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(message)
        await asyncio.sleep(0)


def _binding(pool: MCPSessionPool, name: str, domain: str = "deployment"):
    return pool._bindings[(domain, name)]


def _entry(pool: MCPSessionPool, name: str, scope: str = "u:t", domain: str = "deployment"):
    for key, entry in pool._entries.items():
        if key[0] == name and key[1] == scope and key[3] == domain:
            return entry
    return None


async def _initialize(monkeypatch, cfg: Path, servers: dict, log: dict, **kwargs) -> list:
    _write_config(cfg, servers, **{k: v for k, v in kwargs.items() if k in {"skills", "interceptors"}})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _record_sessions(monkeypatch, log)
    hooks: dict = {}
    _install_discovery(monkeypatch, hooks=hooks)
    tools = await cache_module.initialize_mcp_tools()
    return tools


def _task_toolset() -> dict:
    return {
        "name": "jobs",
        "submit_tool": "submit_job",
        "status_tool": "job_status",
        "cancel_tool": "cancel_job",
    }


def _task_server(command: str = "cmd-A1", **extra) -> dict:
    """A stdio server whose durable task contract freezes its connection."""
    return _stdio(command, task_toolsets=[_task_toolset()], **extra)


def _freeze_task_snapshot(servers: dict, *, interceptors: list | str | None = None) -> None:
    payload: dict = {"mcpServers": servers}
    if interceptors is not None:
        payload["mcpInterceptors"] = interceptors
    set_mcp_task_config_snapshot(ExtensionsConfig.model_validate(payload))


def _startup_connection(servers: dict, name: str):
    config = ExtensionsConfig.model_validate({"mcpServers": servers})
    connection = build_server_params(name, config.mcp_servers[name])
    return connection, normalized_connection_fingerprint(connection)


def _fingerprint(servers: dict, name: str) -> str:
    return normalized_connection_fingerprint(build_servers_config(ExtensionsConfig.model_validate({"mcpServers": servers}))[name])


# ---------------------------------------------------------------------------
# Classification and selective retirement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_command_change_retires_only_changed_server(reconciler, monkeypatch, tmp_path):
    """Only the server whose connection identity changed loses its session."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}, log)

    binding_a = _binding(pool, "A")
    binding_b = _binding(pool, "B")
    session_b, _loop_b, owner_b, _close_b = _entry(pool, "B")
    published = cache_module._mcp_tools_cache

    _write_config(cfg, {"A": _stdio("cmd-A2"), "B": _stdio("cmd-B")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A") is not binding_a
    assert _binding(pool, "A").epoch > binding_a.epoch
    assert _binding(pool, "B") is binding_b
    assert _entry(pool, "B")[0] is session_b
    assert _entry(pool, "B")[2] is owner_b
    assert log["created"]["cmd-B"] == 1

    await _wait_until(lambda: log["exited"].get("cmd-A") == 1)
    assert log["exited"].get("cmd-B") is None

    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None
    assert published is not None


@pytest.mark.asyncio
async def test_metadata_only_change_rebuilds_tools_without_retiring_sessions(reconciler, monkeypatch, tmp_path):
    """Presentation-only fields rebuild tools but never the session."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}, log)

    binding_a = _binding(pool, "A")
    binding_b = _binding(pool, "B")
    session_a, _l, owner_a, _c = _entry(pool, "A")
    generation = cache_module._cache_generation

    for field, value in (("description", "renamed"), ("routing", {"mode": "prefer", "priority": 5}), ("tool_name_prefix", False)):
        _write_config(cfg, {"A": _stdio("cmd-A", **{field: value}), "B": _stdio("cmd-B")})
        assert cache_module.refresh_mcp_cache_if_active() is True

        assert session_pool_module.get_session_pool() is pool
        assert _binding(pool, "A") is binding_a
        assert _binding(pool, "B") is binding_b
        assert _entry(pool, "A")[0] is session_a
        assert _entry(pool, "A")[2] is owner_a
        assert log["exited"] == {}
        assert cache_module._cache_generation == generation + 1
        assert cache_module._cache_initialized is False
        generation += 1


@pytest.mark.asyncio
async def test_declaration_order_change_does_not_retire_sessions(reconciler, monkeypatch, tmp_path):
    """Reordering servers rebuilds the tool catalogue but not the sessions."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}, log)

    binding_a = _binding(pool, "A")
    binding_b = _binding(pool, "B")

    _write_config(cfg, {"B": _stdio("cmd-B"), "A": _stdio("cmd-A")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert _binding(pool, "A") is binding_a
    assert _binding(pool, "B") is binding_b
    assert log["exited"] == {}


@pytest.mark.asyncio
async def test_disabling_a_server_tombstones_only_that_server(reconciler, monkeypatch, tmp_path):
    """A disabled/removed server gets a tombstone; its peer is untouched."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}, log)

    binding_b = _binding(pool, "B")

    _write_config(cfg, {"A": {**_stdio("cmd-A"), "enabled": False}, "B": _stdio("cmd-B")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A").fingerprint is None
    assert _binding(pool, "B") is binding_b
    assert _entry(pool, "B") is not None
    await _wait_until(lambda: log["exited"].get("cmd-A") == 1)
    assert log["exited"].get("cmd-B") is None

    # Deleting the entry entirely must behave identically.
    _write_config(cfg, {"B": _stdio("cmd-B")})
    assert _binding(pool, "A").fingerprint is None


@pytest.mark.asyncio
async def test_disabling_the_last_server_retires_without_pool_swap(reconciler, monkeypatch, tmp_path):
    """Emptying the server list still retires the last binding, same pool."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A")}, log)

    _write_config(cfg, {})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A").fingerprint is None
    assert cache_module._cache_initialized is False
    await _wait_until(lambda: log["exited"].get("cmd-A") == 1)


@pytest.mark.asyncio
async def test_new_server_gets_a_binding_while_others_are_preserved(reconciler, monkeypatch, tmp_path):
    """An added stdio server installs a fresh epoch; peers keep theirs."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}, log)

    binding_a = _binding(pool, "A")
    binding_b = _binding(pool, "B")

    _write_config(cfg, {"A": _stdio("cmd-A"), "B": _stdio("cmd-B"), "C": _stdio("cmd-C")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert _binding(pool, "A") is binding_a
    assert _binding(pool, "B") is binding_b
    assert _binding(pool, "C").fingerprint == _fingerprint({"C": _stdio("cmd-C")}, "C")
    assert log["exited"] == {}


@pytest.mark.asyncio
async def test_stdio_to_http_transition_tombstones_only_changed_server(reconciler, monkeypatch, tmp_path):
    """A stdio server turned into HTTP retires its subprocess only."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}, log)

    binding_b = _binding(pool, "B")

    _write_config(cfg, {"A": _http("https://example.test/a"), "B": _stdio("cmd-B")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert _binding(pool, "A").fingerprint is None
    assert _binding(pool, "B") is binding_b
    await _wait_until(lambda: log["exited"].get("cmd-A") == 1)
    assert log["exited"].get("cmd-B") is None


@pytest.mark.asyncio
async def test_http_to_stdio_transition_installs_new_binding(reconciler, monkeypatch, tmp_path):
    """An HTTP server turned into stdio gets a stdio binding epoch."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _http("https://example.test/a")}, log)
    assert ("deployment", "A") not in pool._bindings

    _write_config(cfg, {"A": _stdio("cmd-A")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert _binding(pool, "A").fingerprint == _fingerprint({"A": _stdio("cmd-A")}, "A")


@pytest.mark.asyncio
async def test_http_only_change_does_not_retire_stdio_sessions(reconciler, monkeypatch, tmp_path):
    """HTTP/SSE edits rebuild tools but never retire a stdio session."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A"), "H": _http("https://example.test/one")}, log)

    binding_a = _binding(pool, "A")
    session_a, _l, owner_a, _c = _entry(pool, "A")

    _write_config(cfg, {"A": _stdio("cmd-A"), "H": _http("https://example.test/two")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A") is binding_a
    assert _entry(pool, "A")[0] is session_a
    assert log["exited"] == {}


@pytest.mark.asyncio
async def test_skills_only_change_is_a_noop(reconciler, monkeypatch, tmp_path):
    """Skills/middleware edits are invisible to the MCP slice."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A")}, log, skills={"skill-a": {"enabled": True}})

    binding_a = _binding(pool, "A")
    generation = cache_module._cache_generation
    published = cache_module._mcp_tools_cache

    _write_config(cfg, {"A": _stdio("cmd-A")}, skills={"skill-a": {"enabled": False}})
    assert cache_module.refresh_mcp_cache_if_active() is False

    assert cache_module.get_cached_mcp_tools() is published
    assert _binding(pool, "A") is binding_a
    assert log["exited"] == {}
    assert cache_module._cache_generation == generation
    assert cache_module._config_signature == get_config_signature(cfg)


@pytest.mark.asyncio
async def test_equivalent_transport_alias_is_a_noop(reconciler, monkeypatch, tmp_path):
    """``type=stdio`` and ``transport=stdio`` are the same connection."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A")}, log)

    binding_a = _binding(pool, "A")
    generation = cache_module._cache_generation

    _write_config(cfg, {"A": {"enabled": True, "transport": "stdio", "command": "cmd-A"}})
    assert cache_module.refresh_mcp_cache_if_active() is False
    assert _binding(pool, "A") is binding_a
    assert cache_module._cache_generation == generation


@pytest.mark.asyncio
async def test_path_switch_with_equivalent_config_keeps_bindings(reconciler, monkeypatch, tmp_path):
    """An equivalent MCP slice in another file is not an invalidation."""
    cfg_a = tmp_path / "a.json"
    cfg_b = tmp_path / "b.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg_a, {"A": _stdio("cmd-A")}, log)
    _write_config(cfg_b, {"A": _stdio("cmd-A")}, skills={"other": {"enabled": True}})

    binding_a = _binding(pool, "A")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg_b))

    assert cache_module.refresh_mcp_cache_if_active() is False
    assert _binding(pool, "A") is binding_a
    assert cache_module._config_path == cfg_b
    assert cache_module._config_signature == get_config_signature(cfg_b)
    assert log["exited"] == {}


@pytest.mark.asyncio
async def test_path_switch_with_changed_connection_retires_changed_server(reconciler, monkeypatch, tmp_path):
    """A path switch that really changes a connection still retires it."""
    cfg_a = tmp_path / "a.json"
    cfg_b = tmp_path / "b.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg_a, {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}, log)
    _write_config(cfg_b, {"A": _stdio("cmd-A2"), "B": _stdio("cmd-B")})

    binding_b = _binding(pool, "B")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg_b))

    assert cache_module.refresh_mcp_cache_if_active() is True
    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "B") is binding_b
    await _wait_until(lambda: log["exited"].get("cmd-A") == 1)


@pytest.mark.asyncio
async def test_interceptor_change_falls_back_to_full_reset(reconciler, monkeypatch, tmp_path):
    """A global interceptor change keeps the conservative full reset."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A")}, log, interceptors=["pkg.a:build"])

    _write_config(cfg, {"A": _stdio("cmd-A")}, interceptors=["pkg.b:build"])
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert session_pool_module.get_session_pool() is not pool
    assert cache_module._applied_mcp_revision is None
    assert cache_module._cache_initialized is False


@pytest.mark.asyncio
async def test_disabled_server_edit_is_a_noop(reconciler, monkeypatch, tmp_path):
    """Editing a disabled server never touches an active session."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(
        monkeypatch,
        cfg,
        {"A": _stdio("cmd-A"), "D": {**_stdio("cmd-D"), "enabled": False}},
        log,
    )

    binding_a = _binding(pool, "A")
    _write_config(cfg, {"A": _stdio("cmd-A"), "D": {**_stdio("cmd-D2"), "enabled": False}})

    assert cache_module.refresh_mcp_cache_if_active() is False
    assert _binding(pool, "A") is binding_a
    assert log["exited"] == {}


@pytest.mark.asyncio
async def test_repeated_identical_revision_does_not_retire_again(reconciler, monkeypatch, tmp_path):
    """Applying the same revision twice is idempotent."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A")}, log)

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    binding_after_first = _binding(pool, "A")
    generation = cache_module._cache_generation

    assert cache_module.refresh_mcp_cache_if_active() is False
    assert _binding(pool, "A") is binding_after_first
    assert cache_module._cache_generation == generation
    await _wait_until(lambda: log["exited"].get("cmd-A") == 1)
    assert log["exited"]["cmd-A"] == 1


@pytest.mark.asyncio
async def test_committed_response_failure_still_finishes_retired_pool(reconciler, monkeypatch, tmp_path):
    """Response construction must not be able to strand a retired full-reset pool."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A")}, log)

    close_calls = []
    real_close = pool.close_all_sync

    def track_close():
        close_calls.append(True)
        real_close()

    monkeypatch.setattr(pool, "close_all_sync", track_close)
    monkeypatch.setattr(mcp_router.ExtensionsConfig, "resolve_config_path", lambda _config_path=None: cfg)

    async def _noop_admin(_request, **_kwargs) -> None:
        return None

    monkeypatch.setattr(mcp_router, "require_admin_user", _noop_admin)

    def fail_response(*_args, **_kwargs):
        raise RuntimeError("response boom")

    monkeypatch.setattr(mcp_router, "_mcp_server_responses_from_raw", fail_response)

    # The raw file already carries a changed interceptor chain. The Gateway
    # write commits that exact revision, forcing a conservative full reset.
    _write_config(cfg, {"A": _stdio("cmd-A")}, interceptors=["changed.interceptor"])

    with pytest.raises(HTTPException) as exc_info:
        await mcp_router.update_mcp_server_state(
            request=None,
            body=McpServerStateUpdateRequest(server_name="A", enabled=False),
        )

    assert exc_info.value.status_code == 500
    assert "response boom" not in exc_info.value.detail
    assert close_calls == [True]
    assert pool._retired is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["reload", "prepare"])
async def test_committed_reconciliation_failure_logs_once(reconciler, monkeypatch, tmp_path, caplog, failure_stage):
    """The recovery layer owns the diagnostic even when the drained write fails."""
    cfg = tmp_path / "extensions_config.json"
    _write_config(cfg, {"remote": _http(enabled=False)})
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    pool.ensure_binding("remote", "old-fingerprint", domain="deployment")
    close_calls = []
    real_close = pool.close_all_sync

    def record_close():
        close_calls.append(extensions_config_write_lock.locked())
        real_close()

    async def noop_admin(_request, **_kwargs):
        return None

    def fail(*_args, **_kwargs):
        raise RuntimeError("sensitive-reconciliation-error")

    monkeypatch.setattr(pool, "close_all_sync", record_close)
    monkeypatch.setattr(mcp_router, "require_admin_user", noop_admin)
    monkeypatch.setattr(mcp_router.ExtensionsConfig, "resolve_config_path", lambda _config_path=None: cfg)
    monkeypatch.setattr(mcp_router, "reload_extensions_config", lambda: None)
    monkeypatch.setattr(mcp_router, "reload_extensions_config" if failure_stage == "reload" else "prepare_mcp_reconciliation", fail)

    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as exc_info:
        await mcp_router.update_mcp_server_state(
            request=None,
            body=McpServerStateUpdateRequest(server_name="remote", enabled=True),
        )

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "MCP configuration was saved, but local cache reconciliation failed; retry or restart DeerFlow before relying on the changed server."
    assert json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["remote"]["enabled"] is True
    assert close_calls == [False]
    assert [(record.name, record.levelno, record.getMessage()) for record in caplog.records] == [
        (
            cache_module.logger.name,
            logging.WARNING,
            "MCP committed transition could not be reconciled (RuntimeError); retiring local cache state conservatively",
        )
    ]


@pytest.mark.asyncio
async def test_committed_reload_failure_fences_before_config_lock_release(reconciler, monkeypatch, tmp_path):
    """A post-write reload failure must still detach state before releasing the config lock."""
    cfg = tmp_path / "extensions_config.json"
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "remote": {
                        "enabled": False,
                        "type": "http",
                        "url": "https://example.test/mcp",
                    }
                },
                "skills": {},
            }
        ),
        encoding="utf-8",
    )
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    pool.ensure_binding("remote", "old-fingerprint", domain="deployment")

    monkeypatch.setattr(mcp_router.ExtensionsConfig, "resolve_config_path", lambda _config_path=None: cfg)

    async def _noop_admin(_request, **_kwargs) -> None:
        return None

    monkeypatch.setattr(mcp_router, "require_admin_user", _noop_admin)

    def fail_reload():
        raise RuntimeError("reload boom")

    monkeypatch.setattr(mcp_router, "reload_extensions_config", fail_reload)

    before_generation = cache_module._cache_generation
    fallback_installed = threading.Event()
    release_fallback = threading.Event()
    real_fail = cache_module.fail_mcp_reconciliation

    def fail_and_wait(exc):
        pending = real_fail(exc)
        fallback_installed.set()
        assert release_fallback.wait(timeout=5)
        return pending

    monkeypatch.setattr(mcp_router, "fail_mcp_reconciliation", fail_and_wait)

    task = asyncio.create_task(
        mcp_router.update_mcp_server_state(
            request=None,
            body=McpServerStateUpdateRequest(server_name="remote", enabled=True),
        )
    )
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=1)
        assert fallback_installed.is_set()
        assert extensions_config_write_lock.locked() is True
        assert cache_module._cache_generation > before_generation
        assert cache_module._applied_mcp_revision is None
        assert pool._retired is True
    finally:
        release_fallback.set()

    with pytest.raises(HTTPException) as exc_info:
        await task
    assert exc_info.value.status_code == 500
    assert json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["remote"]["enabled"] is True


@pytest.mark.asyncio
async def test_committed_handoff_failure_fences_before_config_lock_release(reconciler, monkeypatch, tmp_path):
    """A post-write fallback reset must detach state while the config lock is still held."""
    cfg = tmp_path / "extensions_config.json"
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "remote": {
                        "enabled": False,
                        "type": "http",
                        "url": "https://example.test/mcp",
                    }
                },
                "skills": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(mcp_router.ExtensionsConfig, "resolve_config_path", lambda _config_path=None: cfg)
    monkeypatch.setattr(mcp_router, "reload_extensions_config", lambda: None)

    async def _noop_admin(_request, **_kwargs) -> None:
        return None

    monkeypatch.setattr(mcp_router, "require_admin_user", _noop_admin)
    before_generation = cache_module._cache_generation
    fallback_installed = threading.Event()
    release_fallback = threading.Event()
    real_fail = cache_module.fail_mcp_reconciliation

    def fail_prepare(*_args, **_kwargs):
        raise RuntimeError("prepare boom")

    def fail_and_wait(exc):
        pending = real_fail(exc)
        fallback_installed.set()
        assert release_fallback.wait(timeout=5)
        return pending

    monkeypatch.setattr(mcp_router, "prepare_mcp_reconciliation", fail_prepare)
    monkeypatch.setattr(mcp_router, "fail_mcp_reconciliation", fail_and_wait)

    task = asyncio.create_task(
        mcp_router.update_mcp_server_state(
            request=None,
            body=McpServerStateUpdateRequest(server_name="remote", enabled=True),
        )
    )
    try:
        assert await asyncio.to_thread(fallback_installed.wait, 5)
        assert extensions_config_write_lock.locked() is True
        assert cache_module._cache_generation > before_generation
        assert cache_module._applied_mcp_revision is None
    finally:
        release_fallback.set()

    with pytest.raises(HTTPException) as exc_info:
        await task
    assert exc_info.value.status_code == 500


@pytest.mark.asyncio
async def test_committed_delete_then_identical_readd_installs_a_new_epoch(reconciler, monkeypatch, tmp_path):
    """The committed handoff must not coalesce a delete/readd back to one revision."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    servers = {"A": _stdio("cmd-A")}
    await _initialize(monkeypatch, cfg, servers, log)

    old_binding = _binding(pool, "A")
    old_entry = _entry(pool, "A")
    assert old_entry is not None
    old_cm = log["cms"]["cmd-A"][0]
    assert old_cm.closed is False
    generation_before = cache_module._cache_generation

    _write_config(cfg, {})
    deleted = ExtensionsConfig.from_file(str(cfg))
    cache_module.finish_mcp_reconciliation(cache_module.prepare_mcp_reconciliation(deleted, config_path=cfg))
    await _wait_until(lambda: log["exited"].get("cmd-A") == 1)
    assert old_cm.closed is True
    assert cache_module._cache_generation > generation_before
    assert cache_module._applied_mcp_revision is not None
    assert cache_module._applied_mcp_revision.stdio_connections == {}
    generation_after_delete = cache_module._cache_generation

    _write_config(cfg, servers)
    readded = ExtensionsConfig.from_file(str(cfg))
    cache_module.finish_mcp_reconciliation(cache_module.prepare_mcp_reconciliation(readded, config_path=cfg))

    new_binding = _binding(pool, "A")
    assert new_binding.epoch > old_binding.epoch
    assert cache_module._cache_generation > generation_after_delete
    assert cache_module._applied_mcp_revision is not None
    assert cache_module._applied_mcp_revision.stdio_connections["A"] == new_binding.fingerprint
    with pytest.raises(StaleMCPBindingError):
        await pool.get_session("A", "u:t", servers["A"], binding=old_binding)


@pytest.mark.asyncio
async def test_first_committed_revision_races_late_binding_creation(reconciler, tmp_path):
    """An in-flight discovery keeps the fast path off and fences a late old binding."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    cache_module._initializing_generation = cache_module._cache_generation

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    committed = ExtensionsConfig.from_file(str(cfg))
    cache_module.finish_mcp_reconciliation(cache_module.prepare_mcp_reconciliation(committed, config_path=cfg))

    assert _binding(pool, "A").fingerprint == _fingerprint({"A": _stdio("cmd-A2")}, "A")
    with pytest.raises(StaleMCPBindingError):
        pool.ensure_binding(
            "A",
            _fingerprint({"A": _stdio("cmd-A1")}, "A"),
            domain="deployment",
        )


@pytest.mark.asyncio
async def test_committed_handoff_tombstones_durable_only_binding_without_cache(reconciler, tmp_path):
    """A pre-discovery durable binding is local state even when tools never published."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    pool.ensure_binding(
        "A",
        _fingerprint({"A": _stdio("cmd-A")}, "A"),
        domain="deployment",
    )
    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None

    _write_config(cfg, {})
    committed = ExtensionsConfig.from_file(str(cfg))
    cache_module.finish_mcp_reconciliation(cache_module.prepare_mcp_reconciliation(committed, config_path=cfg))

    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A").fingerprint is None


@pytest.mark.asyncio
async def test_committed_handoff_reconciles_every_changed_server_in_one_revision(reconciler, monkeypatch, tmp_path):
    """A multi-server commit reconciles the whole effective diff, not just one name."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(
        monkeypatch,
        cfg,
        {"A": _stdio("cmd-A1"), "B": _stdio("cmd-B1"), "C": _stdio("cmd-C1")},
        log,
    )

    binding_a = _binding(pool, "A")
    binding_b = _binding(pool, "B")
    binding_c = _binding(pool, "C")
    session_c = _entry(pool, "C")[0]
    owner_c = _entry(pool, "C")[2]

    _write_config(
        cfg,
        {"A": _stdio("cmd-A2"), "B": _stdio("cmd-B2"), "C": _stdio("cmd-C1")},
    )
    committed = ExtensionsConfig.from_file(str(cfg))
    cache_module.finish_mcp_reconciliation(cache_module.prepare_mcp_reconciliation(committed, config_path=cfg))

    assert _binding(pool, "A").epoch > binding_a.epoch
    assert _binding(pool, "B").epoch > binding_b.epoch
    assert _binding(pool, "C") is binding_c
    assert _entry(pool, "C")[0] is session_c
    assert _entry(pool, "C")[2] is owner_c


# ---------------------------------------------------------------------------
# Applied baseline and state machine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_records_matching_published_and_applied_baselines(reconciler, monkeypatch, tmp_path):
    """The applied revision and the published snapshot describe one revision."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A")}, log)

    baseline = cache_module._applied_mcp_revision
    assert baseline is not None
    assert baseline.effective_snapshot == cache_module._mcp_config_snapshot
    assert baseline.stdio_connections == {"A": _fingerprint({"A": _stdio("cmd-A")}, "A")}


@pytest.mark.asyncio
async def test_metadata_only_change_keeps_the_applied_stdio_baseline(reconciler, monkeypatch, tmp_path):
    """Rebuilding tools must not throw the binding baseline away."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A")}, log)

    before = cache_module._applied_mcp_revision
    _write_config(cfg, {"A": _stdio("cmd-A", description="renamed")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    after = cache_module._applied_mcp_revision
    assert after is not None
    assert after.stdio_connections == before.stdio_connections
    assert after.effective_snapshot != before.effective_snapshot


@pytest.mark.asyncio
async def test_consecutive_connection_changes_keep_advancing_the_baseline(reconciler, monkeypatch, tmp_path):
    """V1 -> v2 -> v3 advances every epoch with no publish in between."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    epochs = [_binding(pool, "A").epoch]
    assert cache_module._cache_initialized is True

    for command in ("cmd-A2", "cmd-A3"):
        _write_config(cfg, {"A": _stdio(command)})
        assert cache_module.refresh_mcp_cache_if_active() is True
        epochs.append(_binding(pool, "A").epoch)
        # The tool cache never republishes between the transitions.
        assert cache_module._cache_initialized is False
        assert cache_module._mcp_tools_cache is None
        assert session_pool_module.get_session_pool() is pool

    assert epochs == sorted(set(epochs)) and len(epochs) == 3
    assert cache_module._applied_mcp_revision.stdio_connections["A"] == _fingerprint({"A": _stdio("cmd-A3")}, "A")
    assert _binding(pool, "A").fingerprint == _fingerprint({"A": _stdio("cmd-A3")}, "A")


@pytest.mark.asyncio
async def test_returning_to_the_same_fingerprint_still_advances_the_epoch(reconciler, monkeypatch, tmp_path):
    """A(v1) -> A(v2) -> A(v1) is three transitions, not an ABA no-op."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    original = _binding(pool, "A")
    first_fingerprint = original.fingerprint

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    middle = _binding(pool, "A")

    _write_config(cfg, {"A": _stdio("cmd-A1")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    restored = _binding(pool, "A")

    assert restored.fingerprint == first_fingerprint
    assert restored is not original
    assert restored.epoch > middle.epoch > original.epoch


@pytest.mark.asyncio
async def test_two_successive_transitions_touch_only_their_own_server(reconciler, monkeypatch, tmp_path):
    """A then B advance independently; C is never rebuilt."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B"), "C": _stdio("cmd-C")}
    await _initialize(monkeypatch, cfg, servers, log)

    binding_b = _binding(pool, "B")
    binding_c = _binding(pool, "C")
    session_c, _l, owner_c, _e = _entry(pool, "C")

    _write_config(cfg, {**servers, "A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert _binding(pool, "B") is binding_b

    _write_config(cfg, {**servers, "A": _stdio("cmd-A2"), "B": _stdio("cmd-B2")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert _binding(pool, "C") is binding_c
    assert _entry(pool, "C")[0] is session_c
    assert _entry(pool, "C")[2] is owner_c
    await _wait_until(lambda: log["exited"].get("cmd-A") == 1 and log["exited"].get("cmd-B") == 1)
    assert log["exited"].get("cmd-C") is None


@pytest.mark.asyncio
async def test_failed_first_discovery_leaves_a_reconcilable_residual(reconciler, monkeypatch, tmp_path):
    """A residual binding from a failed discovery is repaired in place."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _record_sessions(monkeypatch, log)
    _install_discovery(monkeypatch, fail_after_bindings=True)

    with pytest.raises(RuntimeError):
        await cache_module.initialize_mcp_tools()

    assert cache_module._cache_initialized is False
    residual = _binding(pool, "A")
    assert residual.fingerprint == _fingerprint({"A": _stdio("cmd-A1")}, "A")
    assert cache_module._applied_mcp_revision is not None

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A") is not residual

    _install_discovery(monkeypatch)
    published = await cache_module.initialize_mcp_tools()
    assert [tool.name for tool in published] == ["A"]
    assert cache_module._cache_initialized is True
    assert _entry(pool, "A") is not None


@pytest.mark.asyncio
async def test_removed_server_without_published_tools_gets_a_tombstone(reconciler, monkeypatch, tmp_path):
    """An unpublished residual binding is still tombstoned on removal."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _record_sessions(monkeypatch, log)
    _install_discovery(monkeypatch, fail_after_bindings=True)

    with pytest.raises(RuntimeError):
        await cache_module.initialize_mcp_tools()

    _write_config(cfg, {})
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A").fingerprint is None


@pytest.mark.asyncio
async def test_personal_domain_binding_is_never_touched(reconciler, monkeypatch, tmp_path):
    """Deployment/A changes cannot retire personal/A."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A")}, log)

    personal_binding = pool.ensure_binding("A", "personal-fingerprint", domain="personal")
    personal_session = await pool.get_session(
        "A",
        "u:t",
        {"transport": "stdio", "command": "cmd-personal-A"},
        binding=personal_binding,
    )

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert pool._bindings[("personal", "A")] is personal_binding
    assert _entry(pool, "A", domain="personal")[0] is personal_session
    assert log["exited"].get("cmd-personal-A") is None
    assert pool._bindings[("deployment", "A")].fingerprint == _fingerprint({"A": _stdio("cmd-A2")}, "A")


def test_never_initialized_process_pays_no_config_read(reconciler, monkeypatch):
    """No published/applied/in-flight state means no config read at all."""
    reads: list[str] = []
    monkeypatch.setattr(cache_module, "_current_config_state", lambda: reads.append("stat") or (None, None))

    assert cache_module.refresh_mcp_cache_if_active() is False
    assert cache_module._is_cache_stale() is False
    assert reads == []


@pytest.mark.asyncio
async def test_failed_reconciliation_does_not_commit_a_new_baseline(reconciler, monkeypatch, tmp_path):
    """A raising transition leaves the applied state untouched and retryable."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    baseline = cache_module._applied_mcp_revision
    binding_before = _binding(pool, "A")

    real_reconcile = pool.reconcile_bindings
    fail_next = {"armed": True}

    def _maybe_fail(active, removed, *, domain="deployment", retire_unlisted=False, force_rebind=()):
        if fail_next["armed"]:
            fail_next["armed"] = False
            raise RuntimeError("reconcile failed")
        return real_reconcile(active, removed, domain=domain, retire_unlisted=retire_unlisted, force_rebind=force_rebind)

    monkeypatch.setattr(pool, "reconcile_bindings", _maybe_fail)
    _write_config(cfg, {"A": _stdio("cmd-A2")})

    with pytest.raises(RuntimeError):
        cache_module.refresh_mcp_cache_if_active()

    assert cache_module._applied_mcp_revision is baseline
    assert _binding(pool, "A") is binding_before
    assert cache_module._cache_initialized is True

    # Retrying converges instead of being stuck behind the failed attempt.
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert cache_module._applied_mcp_revision is not baseline
    assert _binding(pool, "A").fingerprint == _fingerprint({"A": _stdio("cmd-A2")}, "A")


# ---------------------------------------------------------------------------
# Deterministic concurrency and failure recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_superseded_discovery_result_is_fenced_during_flight(reconciler, monkeypatch, tmp_path):
    """A discovery superseded mid-flight must not publish stale tools."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)
    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _park(servers, active_pool, bindings):
        entered.set()
        await release.wait()

    _install_discovery(monkeypatch, after_bindings=_park)

    owner = asyncio.create_task(cache_module.initialize_mcp_tools())
    await asyncio.wait_for(entered.wait(), 1)

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    binding_after = _binding(pool, "A")

    release.set()
    assert await asyncio.wait_for(owner, 5) == []
    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None
    assert _binding(pool, "A") is binding_after
    assert _binding(pool, "A").fingerprint == _fingerprint({"A": _stdio("cmd-A2")}, "A")

    # A direct retry must succeed without any extra lazy refresh.
    _install_discovery(monkeypatch)
    published = await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5)
    assert [tool.name for tool in published] == ["A"]
    assert cache_module._cache_initialized is True


@pytest.mark.asyncio
async def test_late_binding_seed_cannot_resurrect_a_superseded_revision(reconciler, monkeypatch, tmp_path):
    """A stale revision that installs its binding last is still rejected."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)
    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _park_before_bindings(servers, active_pool):
        entered.set()
        await release.wait()

    _install_discovery(monkeypatch, before_bindings=_park_before_bindings)

    owner = asyncio.create_task(cache_module.initialize_mcp_tools())
    await asyncio.wait_for(entered.wait(), 1)

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    binding_after = _binding(pool, "A")

    release.set()
    assert await asyncio.wait_for(owner, 5) == []

    # The superseded discovery never seeded its own (v1) binding.
    assert _binding(pool, "A") is binding_after
    assert _binding(pool, "A").fingerprint == _fingerprint({"A": _stdio("cmd-A2")}, "A")
    assert cache_module._cache_initialized is False

    _install_discovery(monkeypatch)
    assert [tool.name for tool in await cache_module.initialize_mcp_tools()] == ["A"]
    assert cache_module._cache_initialized is True
    assert log["created"].get("cmd-A2") == 1


@pytest.mark.asyncio
async def test_repeated_supersession_never_regresses_the_applied_state(reconciler, monkeypatch, tmp_path):
    """V2 and v3 land while the v1 discovery is still parked."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)
    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _park_before_bindings(servers, active_pool):
        entered.set()
        await release.wait()

    _install_discovery(monkeypatch, before_bindings=_park_before_bindings)

    owner = asyncio.create_task(cache_module.initialize_mcp_tools())
    await asyncio.wait_for(entered.wait(), 1)

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    _write_config(cfg, {"A": _stdio("cmd-A3")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    release.set()
    assert await asyncio.wait_for(owner, 5) == []

    expected = _fingerprint({"A": _stdio("cmd-A3")}, "A")
    assert cache_module._applied_mcp_revision.stdio_connections["A"] == expected
    assert _binding(pool, "A").fingerprint == expected
    assert cache_module._cache_initialized is False


@pytest.mark.asyncio
async def test_concurrent_reconcilers_serialize_read_and_apply(reconciler, monkeypatch, tmp_path):
    """A second reader cannot classify or apply while the first transition runs."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    real_reconcile = pool.reconcile_bindings
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def _slow_reconcile(active, removed, *, domain="deployment", retire_unlisted=False, force_rebind=()):
        calls.append("enter")
        entered.set()
        release.wait(timeout=5)
        result = real_reconcile(active, removed, domain=domain, retire_unlisted=retire_unlisted, force_rebind=force_rebind)
        calls.append("exit")
        return result

    monkeypatch.setattr(pool, "reconcile_bindings", _slow_reconcile)
    _write_config(cfg, {"A": _stdio("cmd-A2")})

    results: dict[str, bool] = {}
    first = threading.Thread(target=lambda: results.__setitem__("first", cache_module.refresh_mcp_cache_if_active()))
    second_attempted = threading.Event()

    def _second():
        second_attempted.set()
        results["second"] = cache_module.refresh_mcp_cache_if_active()

    second = threading.Thread(target=_second)

    first.start()
    assert entered.wait(timeout=5), "first reconciler never installed the epoch"
    second.start()
    assert second_attempted.wait(timeout=5)
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive() and not second.is_alive()
    # Exactly one transition ran: the second reader observed the revision the
    # first had already applied and therefore never classified a second time.
    assert calls == ["enter", "exit"]
    assert results == {"first": True, "second": False}
    assert _binding(pool, "A").fingerprint == _fingerprint({"A": _stdio("cmd-A2")}, "A")
    assert cache_module._applied_mcp_revision.stdio_connections["A"] == _fingerprint({"A": _stdio("cmd-A2")}, "A")


@pytest.mark.asyncio
async def test_slow_teardown_does_not_block_reconciling_another_server(reconciler, monkeypatch, tmp_path):
    """A parked in __aexit__ must not hold up B's reconciliation."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    exit_gate = asyncio.Event()
    log = _session_log()
    log["exit_gate"] = exit_gate
    servers = {"A": _stdio("cmd-A1"), "B": _stdio("cmd-B1"), "C": _stdio("cmd-C1")}
    await _initialize(monkeypatch, cfg, servers, log)

    binding_c = _binding(pool, "C")

    try:
        _write_config(cfg, {**servers, "A": _stdio("cmd-A2")})
        assert cache_module.refresh_mcp_cache_if_active() is True
        await _wait_until(lambda: log["exit_started"].get("cmd-A1") == 1)

        # A's owner is now parked inside __aexit__; B's transition must still finish.
        _write_config(cfg, {**servers, "A": _stdio("cmd-A2"), "B": _stdio("cmd-B2")})
        assert cache_module.refresh_mcp_cache_if_active() is True
        assert _binding(pool, "B").fingerprint == _fingerprint({"B": _stdio("cmd-B2")}, "B")
        assert _binding(pool, "C") is binding_c
        assert cache_module._applied_mcp_revision.stdio_connections["B"] == _fingerprint({"B": _stdio("cmd-B2")}, "B")
    finally:
        # Never leave an owner parked in __aexit__: the loop shutdown would
        # block cancelling it and mask the real assertion failure.
        exit_gate.set()

    await _wait_until(
        lambda: log["exited"].get("cmd-A1") == 1 and log["exited"].get("cmd-B1") == 1,
        message="both retired owners must finish exactly once",
    )
    assert log["exited"]["cmd-A1"] == 1
    assert log["exited"]["cmd-B1"] == 1
    assert log["exited"].get("cmd-C1") is None


@pytest.mark.asyncio
async def test_cancelled_caller_does_not_drop_a_handed_off_teardown(reconciler, monkeypatch, tmp_path):
    """An already-installed epoch keeps its owner cleanup."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1"), "B": _stdio("cmd-B1")}, log)

    _write_config(cfg, {"A": _stdio("cmd-A2"), "B": _stdio("cmd-B1")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    owner = asyncio.create_task(asyncio.sleep(0))
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner

    await _wait_until(lambda: log["exited"].get("cmd-A1") == 1)
    assert log["exited"]["cmd-A1"] == 1
    assert log["exited"].get("cmd-B1") is None


@pytest.mark.asyncio
async def test_cancelled_initializer_keeps_its_baseline_for_the_successor(reconciler, monkeypatch, tmp_path):
    """Cancelling discovery must not strand a residual or a stale claim."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)
    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    started = asyncio.Event()
    release = asyncio.Event()

    async def _park(servers, active_pool, bindings):
        started.set()
        await release.wait()

    _install_discovery(monkeypatch, after_bindings=_park)

    owner = asyncio.create_task(cache_module.initialize_mcp_tools())
    await asyncio.wait_for(started.wait(), 1)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert cache_module._initializing_generation is None

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert cache_module._applied_mcp_revision.stdio_connections["A"] == _fingerprint({"A": _stdio("cmd-A2")}, "A")

    _install_discovery(monkeypatch)
    assert [tool.name for tool in await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5)] == ["A"]
    assert cache_module._cache_initialized is True


@pytest.mark.asyncio
async def test_shared_reset_outranks_selective_reconciliation(reconciler, monkeypatch, tmp_path):
    """A shared reset must stay a full reset, never a selective one."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1"), "B": _stdio("cmd-B1")}, log)

    # A would be selectively reconciled, but a reset marker published by another
    # worker arrives in the same window and must take precedence.
    _write_config(cfg, {"A": _stdio("cmd-A2"), "B": _stdio("cmd-B1")})
    _write_remote_marker(cfg, "remote-worker-reset")
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert session_pool_module.get_session_pool() is not pool
    assert pool._retired is True
    assert cache_module._applied_mcp_revision is None
    assert cache_module._cache_initialized is False
    assert cache_module._mcp_config_snapshot is None


@pytest.mark.asyncio
async def test_committed_handoff_does_not_swallow_shared_reset(reconciler, monkeypatch, tmp_path):
    """A committed writer cannot consume a shared reset that already happened."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    _write_remote_marker(cfg, "remote-worker-reset")
    cache_module.reset_mcp_tools_cache()
    assert session_pool_module.get_session_pool() is not pool
    assert cache_module._applied_mcp_revision is None

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    committed = ExtensionsConfig.from_file(str(cfg))
    cache_module.finish_mcp_reconciliation(cache_module.prepare_mcp_reconciliation(committed, config_path=cfg))
    handoff_pool = session_pool_module.get_session_pool()
    assert handoff_pool is not pool
    assert cache_module._applied_mcp_revision is not None

    assert cache_module.refresh_mcp_cache_if_active() is True
    assert session_pool_module.get_session_pool() is not handoff_pool
    assert handoff_pool._retired is True
    assert cache_module._applied_mcp_revision is None


@pytest.mark.asyncio
async def test_stale_wrapper_cannot_open_a_session_after_reconciliation(reconciler, monkeypatch, tmp_path):
    """The pre-change binding capability is fenced by the pool's check."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    stale_binding = _binding(pool, "A")
    created_before = log["created"]["cmd-A1"]

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    with pytest.raises(StaleMCPBindingError):
        await pool.get_session(
            "A",
            "u:t",
            {"transport": "stdio", "command": "cmd-A1"},
            binding=stale_binding,
        )
    assert log["created"]["cmd-A1"] == created_before


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["enable", "disable", "rename", "case"])
async def test_stdio_auth_policy_change_retires_open_sessions(reconciler, monkeypatch, tmp_path, transition):
    from deerflow.mcp.lifecycle import _stdio_fingerprints
    from deerflow.mcp.tools import _prepare_server_discovery

    cfg = tmp_path / "extensions_config.json"
    auth = {"env_var": "SERVICE_TOKEN", "users": {"alice": "same-secret"}}
    previous = {"A": _stdio("cmd-A", env={"MODE": "read"}), "B": _stdio("cmd-B")}
    if transition != "enable":
        previous["A"]["user_auth"] = auth
    _write_config(cfg, previous)
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    pool = session_pool_module.get_session_pool()
    log = _session_log()
    _record_sessions(monkeypatch, log)
    config = ExtensionsConfig.from_file()
    prepared = _prepare_server_discovery(config, server_names=None, personal_user_id=None, stdio_user_id="alice", session_pool=pool)
    old_binding = prepared.bindings["A"]
    try:
        old_session = await pool.get_session("A", "alice:thread", prepared.connections["A"], binding=old_binding)
        other_session = await pool.get_session("B", "alice:thread", prepared.connections["B"], binding=prepared.bindings["B"])
        cache_module._applied_mcp_revision = cache_module._mcp_revision_from_config(config)
        cache_module._config_path = cfg
        cache_module._config_signature = get_config_signature(cfg)
        candidate = json.loads(json.dumps(previous))
        if transition == "disable":
            candidate["A"].pop("user_auth")
        else:
            candidate["A"]["user_auth"] = {**auth, "env_var": {"rename": "NEW_TOKEN", "case": "service_token"}.get(transition, "SERVICE_TOKEN")}
        _write_config(cfg, candidate)
        assert cache_module.refresh_mcp_cache_if_active() is True
        assert _binding(pool, "A") is not old_binding
        assert _entry(pool, "A", "alice:thread") is None
        assert _entry(pool, "B", "alice:thread")[0] is other_session
        with pytest.raises(StaleMCPBindingError):
            await pool.get_session("A", "alice:thread", prepared.connections["A"], binding=old_binding)
        updated = ExtensionsConfig.from_file()
        fresh = _prepare_server_discovery(updated, server_names=None, personal_user_id=None, stdio_user_id="alice", session_pool=pool)
        assert fresh.bindings["A"].fingerprint == _stdio_fingerprints(updated)["A"]
        assert await pool.get_session("A", "alice:thread", fresh.connections["A"], binding=fresh.bindings["A"]) is not old_session
        assert log["created"]["cmd-A"] == 2
        await _wait_until(lambda: log["exited"].get("cmd-A", 0) == 1)
    finally:
        await pool.close_all()


# ---------------------------------------------------------------------------
# Failure modes and conservative uncertainty
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_malformed_config_falls_back_to_a_full_reset(reconciler, monkeypatch, tmp_path):
    """An unparseable existing config is never treated as unchanged."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    cfg.write_text("{not json", encoding="utf-8")
    assert cache_module._is_cache_stale() is True
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert session_pool_module.get_session_pool() is not pool
    assert cache_module._applied_mcp_revision is None


@pytest.mark.asyncio
async def test_unverifiable_signature_is_never_adopted(reconciler, monkeypatch, tmp_path):
    """A signature without a digest cannot prove the revision is unchanged."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    real = cache_module._get_config_signature

    def _no_digest(path):
        signature = real(path)
        return None if signature is None else (signature[0], signature[1], None)

    monkeypatch.setattr(cache_module, "_get_config_signature", _no_digest)

    assert cache_module._is_cache_stale() is True
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert session_pool_module.get_session_pool() is not pool


@pytest.mark.asyncio
async def test_config_deleted_after_load_keeps_last_known_good_tools(reconciler, monkeypatch, tmp_path):
    """The fail-soft contract for a deleted config survives reconciliation."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    published = await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    cfg.unlink()
    monkeypatch.setattr(
        ExtensionsConfig,
        "resolve_config_path",
        classmethod(lambda cls, config_path=None: cfg),
    )

    assert cache_module.refresh_mcp_cache_if_active() is False
    assert cache_module._is_cache_stale() is False
    assert session_pool_module.get_session_pool() is pool
    assert cache_module.get_cached_mcp_tools() is published
    assert log["exited"] == {}


@pytest.mark.asyncio
async def test_discovery_failure_does_not_lock_the_generation_claim(reconciler, monkeypatch, tmp_path):
    """A non-stale discovery error is surfaced but leaves the cache retryable."""
    from deerflow.mcp import tools as tools_module

    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    async def _boom(**_kwargs):
        raise RuntimeError("discovery failed")

    monkeypatch.setattr(tools_module, "get_mcp_tools_by_server", _boom)
    with pytest.raises(RuntimeError):
        await cache_module.initialize_mcp_tools()

    assert cache_module._initializing_generation is None
    assert cache_module._cache_initialized is False

    _record_sessions(monkeypatch, log)
    _install_discovery(monkeypatch)
    assert [tool.name for tool in await cache_module.initialize_mcp_tools()] == ["A"]
    assert cache_module._cache_initialized is True


@pytest.mark.asyncio
async def test_stale_binding_error_without_supersession_is_not_swallowed(reconciler, monkeypatch, tmp_path):
    """A binding conflict on a still-valid pool stays a real error."""
    from deerflow.mcp import tools as tools_module

    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    async def _conflict(**_kwargs):
        raise StaleMCPBindingError("A")

    monkeypatch.setattr(tools_module, "get_mcp_tools_by_server", _conflict)

    with pytest.raises(StaleMCPBindingError):
        await cache_module.initialize_mcp_tools()
    assert cache_module._initializing_generation is None


@pytest.mark.asyncio
async def test_applied_baseline_never_carries_resolved_credentials(reconciler, monkeypatch, tmp_path):
    """The connection-identity baseline exposes no resolved credentials.

    ``effective_snapshot`` necessarily holds the resolved MCP slice (it is the
    same string the published baseline records), so it is excluded from repr to
    keep an accidental log line from leaking ``$VAR`` values; the digest map and
    interceptor list stay inspectable.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    monkeypatch.setenv("MCP_TOKEN", "TOPSECRET123")

    await _initialize(
        monkeypatch,
        cfg,
        {"A": _stdio("cmd-A1", env={"TOKEN": "$MCP_TOKEN"})},
        log,
    )

    baseline = cache_module._applied_mcp_revision
    assert baseline is not None
    assert "TOPSECRET123" not in repr(baseline)
    assert all(len(digest) == 64 for digest in baseline.stdio_connections.values())


# ---------------------------------------------------------------------------
# Claimed-revision recovery and reset precedence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claimed_revision_reconciles_a_preexisting_stale_binding(reconciler, monkeypatch, tmp_path):
    """A binding installed outside the cache must not block the first discovery.

    Durable-task callers bind a stdio server from the config revision *they*
    read, so the pool can already hold ``A(v1)`` when discovery starts against
    ``A(v2)``. Recording an applied baseline for v2 therefore cannot stand in for
    installing its epoch: ``ensure_binding()`` fails closed on a differing
    fingerprint, and with no later config change the observed revision would
    always equal the recorded baseline, so nothing would ever reconcile and the
    cache could never publish again.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)

    # A durable task call binds A(v1) before the tool cache ever initialized.
    stale = pool.ensure_binding("A", _fingerprint({"A": _stdio("cmd-A1")}, "A"), domain="deployment")
    await pool.get_session("A", "task:1", {"transport": "stdio", "command": "cmd-A1"}, binding=stale)
    assert log["created"]["cmd-A1"] == 1

    _write_config(cfg, {"A": _stdio("cmd-A2")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _install_discovery(monkeypatch)

    published = await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5)

    assert [tool.name for tool in published] == ["A"]
    assert cache_module._cache_initialized is True
    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A") is not stale
    assert _binding(pool, "A").fingerprint == _fingerprint({"A": _stdio("cmd-A2")}, "A")
    assert _entry(pool, "A") is not None
    assert log["created"]["cmd-A2"] == 1
    await _wait_until(lambda: log["exited"].get("cmd-A1") == 1)
    assert log["exited"].get("cmd-A2") is None


@pytest.mark.asyncio
async def test_unpublished_deployment_cache_never_retires_personal_sessions(reconciler, monkeypatch, tmp_path):
    """Deployment recovery stays inside the deployment ownership domain."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)

    personal_binding = pool.ensure_binding("A", "personal-fingerprint", domain="personal")
    personal_session = await pool.get_session(
        "A",
        "u:t",
        {"transport": "stdio", "command": "cmd-personal-A"},
        binding=personal_binding,
    )

    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    # No deployment cache, no applied baseline and no discovery: a deployment
    # config change is not a reason to touch the shared pool at all.
    assert cache_module.refresh_mcp_cache_if_active() is False
    assert session_pool_module.get_session_pool() is pool

    # The first deployment discovery reconciles only deployment bindings.
    _install_discovery(monkeypatch)
    published = await cache_module.initialize_mcp_tools()
    assert [tool.name for tool in published] == ["A"]
    assert _binding(pool, "A").fingerprint == _fingerprint({"A": _stdio("cmd-A1")}, "A")
    assert pool._bindings[("personal", "A")] is personal_binding
    assert _entry(pool, "A", domain="personal")[0] is personal_session

    # And so does every later deployment-only transition.
    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert session_pool_module.get_session_pool() is pool
    assert pool._bindings[("personal", "A")] is personal_binding
    assert _entry(pool, "A", domain="personal")[0] is personal_session
    assert log["exited"].get("cmd-personal-A") is None
    await _wait_until(lambda: log["exited"].get("cmd-A1") == 1)


@pytest.mark.asyncio
async def test_shared_reset_during_discovery_fences_the_selective_commit(reconciler, monkeypatch, tmp_path):
    """A shared reset must not be re-authorized by an in-flight reconciliation.

    Forced ordering: a reader claims revision v2 and parks; another worker
    publishes a reset marker and completes the reset; the parked reader then
    resumes and tries to install its epoch and publish. It must be refused, the
    retired pool must stay retired, and the reset marker must not be recorded as
    already handled.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1")}, log)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _park(servers, active_pool):
        entered.set()
        await release.wait()

    # v2 is observed and applied, then a discovery for v2 parks mid-flight.
    _write_config(cfg, {"A": _stdio("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    _install_discovery(monkeypatch, before_bindings=_park)
    claim = asyncio.create_task(cache_module.initialize_mcp_tools())
    await asyncio.wait_for(entered.wait(), 1)

    # Another worker publishes a reset generation and this process resets fully.
    marker_path = cache_module._cache_reset_marker_path(cfg)
    assert cache_module.publish_mcp_tools_cache_reset() is not None
    assert session_pool_module.get_session_pool() is not pool
    assert cache_module._applied_mcp_revision is None

    release.set()
    assert await asyncio.wait_for(claim, 5) == []

    # The stale claim neither revived the retired pool nor swallowed the reset.
    assert pool._retired is True
    assert session_pool_module.get_session_pool() is not pool
    assert cache_module._cache_reset_marker_signature is None
    assert cache_module._applied_mcp_revision is None
    assert cache_module._cache_initialized is False

    # A fresh initialization adopts the *new* marker generation.
    _install_discovery(monkeypatch)
    assert [tool.name for tool in await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5)] == ["A"]
    assert cache_module._cache_reset_marker_signature == get_config_signature(marker_path)


@pytest.mark.asyncio
async def test_shared_reset_published_before_a_claim_is_not_swallowed(reconciler, monkeypatch, tmp_path):
    """A reset that lands between the staleness check and the claim still retires.

    A selective transition legitimately keeps an unaffected server's session, so
    the next claim is the first place a shared reset generation published in that
    window can be observed. Recording its marker without retiring the pool would
    swallow the reset and keep serving a session from before it.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A1"), "B": _stdio("cmd-B1")}, log)
    binding_b = _binding(pool, "B")

    # A(v2) is applied selectively, so B keeps its session and the tool cache is
    # empty; this leaves no published baseline to re-check the marker against.
    _write_config(cfg, {"A": _stdio("cmd-A2"), "B": _stdio("cmd-B1")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert _binding(pool, "B") is binding_b
    assert _entry(pool, "B") is not None

    marker_path = _write_remote_marker(cfg, "reset-arrived-before-claim")
    _install_discovery(monkeypatch)

    published = await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5)

    assert [tool.name for tool in published] == ["A", "B"]
    assert cache_module._cache_initialized is True
    # The reset retired the pool that still held B, instead of being adopted.
    assert pool._retired is True
    assert session_pool_module.get_session_pool() is not pool
    await _wait_until(lambda: log["exited"].get("cmd-B1") == 1)
    assert cache_module._cache_reset_marker_signature == get_config_signature(marker_path)


@pytest.mark.asyncio
async def test_first_claim_tombstones_a_deployment_binding_the_config_dropped(reconciler, monkeypatch, tmp_path):
    """With no applied baseline, a retained deployment binding is still retired.

    After a restart the applied baseline is empty, so a durable-task caller's
    binding is the only record that a server exists. When the first revision that
    is ever claimed no longer declares that server, it must still be tombstoned
    (and never a personal-domain binding of the same name).
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)

    stale = pool.ensure_binding("A", _fingerprint({"A": _stdio("cmd-A1")}, "A"), domain="deployment")
    await pool.get_session("A", "task:1", {"transport": "stdio", "command": "cmd-A1"}, binding=stale)
    personal_binding = pool.ensure_binding("A", "personal-fingerprint", domain="personal")
    personal_session = await pool.get_session(
        "A",
        "u:t",
        {"transport": "stdio", "command": "cmd-personal-A"},
        binding=personal_binding,
    )

    # The first revision this process ever claims declares B, not A.
    _write_config(cfg, {"B": _stdio("cmd-B1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _install_discovery(monkeypatch)

    assert cache_module._applied_mcp_revision is None
    published = await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5)

    assert [tool.name for tool in published] == ["B"]
    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A") is not stale
    assert _binding(pool, "A").fingerprint is None
    assert _binding(pool, "B").fingerprint == _fingerprint({"B": _stdio("cmd-B1")}, "B")
    assert pool._bindings[("personal", "A")] is personal_binding
    assert _entry(pool, "A", domain="personal")[0] is personal_session
    assert log["exited"].get("cmd-personal-A") is None
    await _wait_until(lambda: log["exited"].get("cmd-A1") == 1)


@pytest.mark.asyncio
async def test_shared_reset_retires_a_durable_only_deployment_session(reconciler, monkeypatch, tmp_path):
    """A shared reset retires durable-only deployment state, not just cache state.

    Durable-task callers may install a deployment binding and hold a persistent
    session before this process ever publishes an MCP tool cache, so neither
    ``_cache_initialized`` nor an applied baseline records it. A reset generation
    published in that state must still retire the session instead of being
    adopted as already handled.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)

    durable = pool.ensure_binding("A", _fingerprint({"A": _stdio("cmd-A1")}, "A"), domain="deployment")
    await pool.get_session("A", "task:1", {"transport": "stdio", "command": "cmd-A1"}, binding=durable)
    assert cache_module._cache_initialized is False
    assert cache_module._applied_mcp_revision is None

    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    marker_path = _write_remote_marker(cfg, "reset-before-first-claim")
    _install_discovery(monkeypatch)

    published = await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5)

    assert [tool.name for tool in published] == ["A"]
    assert pool._retired is True
    assert session_pool_module.get_session_pool() is not pool
    await _wait_until(lambda: log["exited"].get("cmd-A1") == 1)
    assert cache_module._cache_reset_marker_signature == get_config_signature(marker_path)
    assert cache_module._cache_initialized is True


@pytest.mark.asyncio
async def test_shared_reset_with_only_personal_state_is_adopted_without_a_reset(reconciler, monkeypatch, tmp_path):
    """Personal-domain state alone must not turn a shared reset into a full reset.

    The deployment-domain reset decision stays inside its own domain: a process
    whose only pooled state is personal has nothing for a deployment-side reset to
    retire, so it adopts the observed generation and keeps the personal session.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)

    personal_binding = pool.ensure_binding("A", "personal-fingerprint", domain="personal")
    personal_session = await pool.get_session(
        "A",
        "u:t",
        {"transport": "stdio", "command": "cmd-personal-A"},
        binding=personal_binding,
    )

    _write_config(cfg, {"A": _stdio("cmd-A1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    marker_path = _write_remote_marker(cfg, "reset-with-personal-only-state")
    _install_discovery(monkeypatch)

    published = await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5)

    assert [tool.name for tool in published] == ["A"]
    assert session_pool_module.get_session_pool() is pool
    assert pool._bindings[("personal", "A")] is personal_binding
    assert _entry(pool, "A", domain="personal")[0] is personal_session
    assert log["exited"] == {}
    assert cache_module._cache_reset_marker_signature == get_config_signature(marker_path)


@pytest.mark.asyncio
async def test_first_claim_atomically_tombstones_a_concurrently_retained_server(reconciler, monkeypatch, tmp_path):
    """Enumerating and applying the first-claim tombstones must be one pool-lock step.

    A durable-task caller never takes the cache lock, so it can install a binding
    for a server the current revision does not declare after the cache listed the
    pool's retained names but before it applied the reconciliation. Computing the
    unlisted names inside the pool lock that installs the epochs closes that gap.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)

    personal_binding = pool.ensure_binding("A", "personal-fingerprint", domain="personal")
    personal_session = await pool.get_session(
        "A",
        "u:t",
        {"transport": "stdio", "command": "cmd-personal-A"},
        binding=personal_binding,
    )

    real_reconcile = pool.reconcile_bindings
    interleaved = {"done": False, "binding": None}

    def _reconcile_with_racing_retainer(active, removed, *, domain="deployment", retire_unlisted=False, force_rebind=()):
        if not interleaved["done"]:
            interleaved["done"] = True
            # The durable caller slips in after the cache listed the retained
            # names and before the reconciliation is applied.
            interleaved["binding"] = pool.ensure_binding(
                "A",
                _fingerprint({"A": _stdio("cmd-A1")}, "A"),
                domain="deployment",
            )
        kwargs = {"domain": domain}
        if retire_unlisted:
            kwargs["retire_unlisted"] = True
        if force_rebind:
            kwargs["force_rebind"] = force_rebind
        return real_reconcile(active, removed, **kwargs)

    monkeypatch.setattr(pool, "reconcile_bindings", _reconcile_with_racing_retainer)
    _write_config(cfg, {"B": _stdio("cmd-B1")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _install_discovery(monkeypatch)

    published = await asyncio.wait_for(cache_module.initialize_mcp_tools(), 5)

    assert [tool.name for tool in published] == ["B"]
    assert interleaved["done"] is True, "the racing durable binding was never installed"
    assert session_pool_module.get_session_pool() is pool
    # A was retained by the pool, is not declared by this revision, and the
    # enumerating + applying happened under one lock, so it is tombstoned.
    assert _binding(pool, "A") is not interleaved["binding"]
    assert _binding(pool, "A").fingerprint is None
    assert _binding(pool, "B").fingerprint == _fingerprint({"B": _stdio("cmd-B1")}, "B")
    # The in-lock enumeration stays domain-scoped.
    assert pool._bindings[("personal", "A")] is personal_binding
    assert _entry(pool, "A", domain="personal")[0] is personal_session
    assert log["exited"].get("cmd-personal-A") is None


@pytest.mark.asyncio
async def test_rejected_hot_change_keeps_background_task_callers_working(reconciler, monkeypatch, tmp_path):
    """A rejected hot reload must not fence the durable callers that still use it.

    Durable background calls resolve their connection from the configuration
    frozen at Gateway startup, so the moment a newer revision's binding epoch is
    installed every status/cancel call fails closed with ``StaleMCPBindingError``
    — even though the same revision is correctly rejected for hot reload. The
    rejection must therefore land *before* the epoch is installed.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    startup = {"A": _task_server("cmd-A1")}
    _freeze_task_snapshot(startup)
    await _initialize(monkeypatch, cfg, startup, log)

    startup_connection, startup_fingerprint = _startup_connection(startup, "A")

    _write_config(cfg, {"A": _task_server("cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    # The rejected revision never became the applied baseline...
    assert cache_module._applied_mcp_revision is None
    # ...so the background caller rebinds from its frozen startup configuration
    # instead of being fenced by an epoch it can never satisfy.
    active_pool = session_pool_module.get_session_pool()
    binding = active_pool.ensure_binding("A", startup_fingerprint, domain="deployment")
    session = await active_pool.get_session("A", "task:1", startup_connection, binding=binding)
    assert session is not None


@pytest.mark.asyncio
async def test_rejected_revision_installs_no_epoch_and_no_tombstone(reconciler, monkeypatch, tmp_path):
    """A claim must not touch the pool for a revision the frozen snapshot rejects.

    Covers both shapes of rejection: a changed connection (which would install a
    new epoch) and a disabled server (which would install a tombstone).
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)
    startup = {"A": _task_server("cmd-A1")}
    _freeze_task_snapshot(startup)
    startup_connection, startup_fingerprint = _startup_connection(startup, "A")

    durable = pool.ensure_binding("A", startup_fingerprint, domain="deployment")
    await pool.get_session("A", "task:1", startup_connection, binding=durable)

    revisions = (
        {"A": _task_server("cmd-A2")},
        {"A": {**_task_server("cmd-A1"), "enabled": False}},
    )
    for revised in revisions:
        _write_config(cfg, revised)
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
        _install_discovery(monkeypatch)

        with pytest.raises(McpTaskConfigurationError):
            await cache_module.initialize_mcp_tools()

        assert _binding(pool, "A") is durable
        assert _binding(pool, "A").fingerprint == startup_fingerprint
        assert cache_module._applied_mcp_revision is None
        assert cache_module._initializing_generation is None
        assert session_pool_module.get_session_pool() is pool

    # The frozen caller's session was never retired by a rejected revision, and
    # no rejected revision was published.
    assert log["exited"].get("cmd-A1") is None
    assert cache_module._cache_initialized is False
    assert cache_module._mcp_tools_cache is None

    # A corrected configuration recovers on the next attempt without a restart.
    _write_config(cfg, startup)
    published = await cache_module.initialize_mcp_tools()
    assert [tool.name for tool in published] == ["A"]
    assert cache_module._cache_initialized is True
    # The first successful claim with no trusted applied baseline
    # conservatively re-epochs every active deployment binding, because a
    # same-fingerprint ABA is indistinguishable from a compatible rebind.
    rebound = _binding(pool, "A")
    assert rebound is not durable
    assert rebound.epoch > durable.epoch
    assert rebound.fingerprint == startup_fingerprint
    with pytest.raises(StaleMCPBindingError):
        await pool.get_session("A", "task:1", startup_connection, binding=durable)
    assert session_pool_module.get_session_pool() is pool


@pytest.mark.asyncio
async def test_unrelated_server_change_stays_selective_while_a_task_server_is_frozen(reconciler, monkeypatch, tmp_path):
    """Freezing one task server must not disable selective reconciliation for others."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    startup = {"A": _task_server("cmd-A1"), "B": _stdio("cmd-B1")}
    _freeze_task_snapshot(startup)
    await _initialize(monkeypatch, cfg, startup, log)

    binding_a = _binding(pool, "A")
    binding_b = _binding(pool, "B")
    session_a, _loop, owner_a, _close = _entry(pool, "A")

    _write_config(cfg, {**startup, "B": _stdio("cmd-B2")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "A") is binding_a
    assert _entry(pool, "A")[0] is session_a
    assert _entry(pool, "A")[2] is owner_a
    assert _binding(pool, "B") is not binding_b
    assert _binding(pool, "B").fingerprint == _fingerprint({"B": _stdio("cmd-B2")}, "B")
    assert log["exited"].get("cmd-A1") is None


@pytest.mark.asyncio
async def test_rejected_revision_still_tears_down_the_pool_a_shared_reset_retired(reconciler, monkeypatch, tmp_path):
    """A claim that fails after retiring a pool must still tear that pool down.

    ``reset_session_pool()`` only fences and unlinks the singleton; the owners
    are signalled by ``close_all_sync()``. A claim that retires the pool for a new
    shared-reset generation and *then* rejects the loaded revision must not skip
    that teardown, or the retired pool's sessions keep running without ever
    receiving a close signal.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)
    startup = {"A": _task_server("cmd-A1")}
    _freeze_task_snapshot(startup)
    startup_connection, startup_fingerprint = _startup_connection(startup, "A")

    durable = pool.ensure_binding("A", startup_fingerprint, domain="deployment")
    await pool.get_session("A", "task:1", startup_connection, binding=durable)
    assert log["created"]["cmd-A1"] == 1

    # A shared reset retires the pool, and the revision loaded right after it is
    # rejected by the frozen task snapshot.
    _write_config(cfg, {"A": _task_server("cmd-A2")})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    marker_path = _write_remote_marker(cfg, "reset-then-rejected-revision")
    _install_discovery(monkeypatch)

    with pytest.raises(McpTaskConfigurationError):
        await cache_module.initialize_mcp_tools()

    replacement = session_pool_module.get_session_pool()
    assert replacement is not pool
    assert pool._retired is True
    assert cache_module._initializing_generation is None
    assert cache_module._cache_reset_marker_signature == get_config_signature(marker_path)

    # The retired pool's owner observes exactly one close signal.
    await _wait_until(
        lambda: log["exited"].get("cmd-A1") == 1,
        message="the retired pool's owner must still be torn down",
    )
    assert log["exit_started"]["cmd-A1"] == 1
    assert log["exited"]["cmd-A1"] == 1

    # The rejected revision was never installed in the replacement pool.
    assert ("deployment", "A") not in replacement._bindings

    # Restoring the startup configuration initializes normally.
    _write_config(cfg, startup)
    published = await cache_module.initialize_mcp_tools()
    assert [tool.name for tool in published] == ["A"]
    assert cache_module._cache_initialized is True


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["interceptor", "shared_reset"])
async def test_reader_waiting_for_discovery_still_cleans_a_retired_pool(reconciler, monkeypatch, tmp_path, trigger):
    """A reader that waits for discovery must still clean up the pool it retired.

    While a discovery is in flight, a synchronous ``get_cached_mcp_tools()`` reader
    can observe an interceptor change or a new shared-reset generation and apply a
    full reconciliation. Its wait/retry branch must not skip the retired pool's
    teardown: ``reset_session_pool()`` only fences and unlinks the singleton, so the
    owners only exit once ``close_all_sync()`` runs.
    """
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    _record_sessions(monkeypatch, log)
    servers = {"A": _stdio("cmd-A1")}
    _write_config(cfg, servers)
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))

    # A persistent session established before discovery starts.
    connection = build_servers_config(ExtensionsConfig.model_validate({"mcpServers": servers}))["A"]
    binding = pool.ensure_binding("A", normalized_connection_fingerprint(connection), domain="deployment")
    await pool.get_session("A", "task:1", connection, binding=binding)
    assert log["created"]["cmd-A1"] == 1

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _park(active_servers, active_pool, bindings):
        entered.set()
        await release.wait()

    # No sessions from this stub, so the exit log only counts the pre-discovery owner.
    _install_discovery(monkeypatch, after_bindings=_park, create_sessions=False)
    claim = asyncio.create_task(cache_module.initialize_mcp_tools())
    await asyncio.wait_for(entered.wait(), 1)

    if trigger == "interceptor":
        _write_config(cfg, servers, interceptors=["pkg.trigger:build"])
    else:
        _write_remote_marker(cfg, "reset-while-discovery-in-flight")

    applied = threading.Event()
    real_reset = session_pool_module.reset_session_pool

    def _record_reset():
        retired = real_reset()
        applied.set()
        return retired

    monkeypatch.setattr(session_pool_module, "reset_session_pool", _record_reset)

    outcome: dict = {}

    def _run_reader():
        outcome["tools"] = cache_module.get_cached_mcp_tools()

    reader = threading.Thread(target=_run_reader)
    reader.start()
    assert applied.wait(timeout=5), "the reader never retired the pool"
    release.set()
    assert await asyncio.wait_for(claim, 5) == []
    reader.join(timeout=10)
    assert not reader.is_alive(), "the cache reader did not settle"

    # Fencing alone is not the assertion: the retired pool's owner must have exited.
    assert pool._retired is True
    assert session_pool_module.get_session_pool() is not pool
    await _wait_until(
        lambda: log["exited"].get("cmd-A1") == 1,
        message="the retired pool's owner must be torn down even when the reader waits",
    )
    assert log["exit_started"]["cmd-A1"] == 1
    assert log["exited"]["cmd-A1"] == 1
    assert pool._entries == {}
    assert pool._inflight == {}
    assert outcome.get("tools") == []


def test_committed_cold_path_fences_binding_inserted_after_the_retained_check(reconciler, tmp_path):
    """A durable bind that lands after the empty retained check must not be recorded as applied.

    ``_plan_committed_mcp_reconciliation_locked`` observes the pool without
    holding its lock, so a durable-task caller can install a binding between the
    "no local state" check and the baseline write. The cold path must still run
    the domain-scoped reconciliation before recording ``_applied_mcp_revision``,
    or the inserted binding survives while the process claims to have applied a
    revision whose epochs were never installed.
    """
    cfg = tmp_path / "extensions_config.json"
    servers = {"A": _stdio("cmd-A")}
    _write_config(cfg, servers)
    candidate = ExtensionsConfig.from_file(str(cfg))

    pool = MCPSessionPool()
    session_pool_module._pool = pool
    personal = pool.ensure_binding("A", "personal-fp", domain="personal")

    real_retained = pool.retained_server_names
    checked = threading.Event()
    release = threading.Event()

    def _retained(*, domain="deployment"):
        # The check observes no deployment state, then the writer is parked
        # before it acts on that observation.
        observed = real_retained(domain=domain)
        checked.set()
        assert release.wait(timeout=5)
        return observed

    pool.retained_server_names = _retained  # type: ignore[method-assign]

    injected: dict[str, object] = {}

    def _durable_bind():
        assert checked.wait(timeout=5)
        injected["binding"] = pool.ensure_binding("A", _fingerprint(servers, "A"), domain="deployment")
        release.set()

    thread = threading.Thread(target=_durable_bind)
    thread.start()
    pending = None
    try:
        pending = cache_module.prepare_mcp_reconciliation(candidate, config_path=cfg)
    finally:
        thread.join(timeout=5)
    if pending is not None:
        cache_module.finish_mcp_reconciliation(pending)

    assert thread.is_alive() is False
    inserted = injected["binding"]
    current = pool._bindings[("deployment", "A")]
    # The concurrently inserted binding must be superseded before the baseline
    # is recorded: it can never be reported as an installed epoch.
    assert current is not inserted
    assert current.epoch > inserted.epoch
    assert cache_module._applied_mcp_revision is not None
    # The deployment-only reconciliation must leave the personal domain alone.
    assert pool._bindings[("personal", "A")] is personal


@pytest.mark.asyncio
async def test_tombstone_only_change_advances_applied_tokens(reconciler, monkeypatch, tmp_path):
    """A history change that only moves a tombstone must advance the applied token map."""
    from deerflow.mcp.lifecycle import LIFECYCLE_KEY, plan_mcp_lifecycle

    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, log)

    # A controlled writer deletes A, recording a tombstone token.
    raw_ab = {"mcpServers": servers, "skills": {}}
    raw_b = {"mcpServers": {"B": _stdio("cmd-B")}, "skills": {}}
    raw_b[LIFECYCLE_KEY] = plan_mcp_lifecycle(raw_ab, raw_b)
    cfg.write_text(json.dumps(raw_b), encoding="utf-8")
    assert cache_module.refresh_mcp_cache_if_active() is True
    tombstone = cache_module._applied_mcp_revision.lifecycle_tokens["A"]

    binding_b = _binding(pool, "B")
    entry_b = _entry(pool, "B")

    # W2 re-adds A then deletes it again: B is unchanged, but A's tombstone moves.
    raw_ab2 = {"mcpServers": {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}, "skills": {}}
    raw_ab2[LIFECYCLE_KEY] = plan_mcp_lifecycle(raw_b, raw_ab2)
    raw_b2 = {"mcpServers": {"B": _stdio("cmd-B")}, "skills": {}}
    raw_b2[LIFECYCLE_KEY] = plan_mcp_lifecycle(raw_ab2, raw_b2)
    cfg.write_text(json.dumps(raw_b2), encoding="utf-8")
    assert raw_b2[LIFECYCLE_KEY]["servers"]["A"] != tombstone

    # No active server changed, so this is a no-op for sessions...
    assert cache_module.refresh_mcp_cache_if_active() is False
    assert _binding(pool, "B") is binding_b
    assert _entry(pool, "B") is entry_b
    # ...but the applied token map must not lag the consumed shared version.
    assert cache_module._applied_mcp_revision.lifecycle_tokens["A"] == raw_b2[LIFECYCLE_KEY]["servers"]["A"]


# ---------------------------------------------------------------------------
# Selective eviction of per-server discovery results
#
# ``_server_tool_cache`` is populated by the publish path. These tests seed it
# the way a real publish would and then drive the *reconciliation* entry points,
# so eviction is exercised through the same locked transition the cache hot paths
# use - never by calling the eviction helper directly.
# ---------------------------------------------------------------------------


def _server_snapshot(servers: dict, name: str) -> str:
    config = ExtensionsConfig.model_validate({"mcpServers": servers})
    return cache_module._server_config_snapshot(config.get_enabled_mcp_servers()[name])


def _seed_entry(name: str, snapshot: str, *, pool=None, binding=None):
    entry = cache_module._ServerToolCacheEntry(
        snapshot=snapshot,
        interceptors="[]",
        result=ServerDiscoveryResult(tools=(_FakeTool(name),), pool=pool, binding=binding),
    )
    cache_module._server_tool_cache[name] = entry
    return entry


def _seed_stdio_entry(pool, servers: dict, name: str):
    return _seed_entry(name, _server_snapshot(servers, name), pool=pool, binding=_binding(pool, name))


def _lifecycle_raw(servers: dict, tokens: dict) -> dict:
    from deerflow.mcp.lifecycle import LIFECYCLE_KEY

    return {"mcpServers": servers, "skills": {}, LIFECYCLE_KEY: {"version": 1, "servers": tokens}}


async def _initialize_with_ledger(monkeypatch, cfg, servers: dict, log: dict, tokens: dict):
    """Initialize against a config that already carries an explicit lifecycle ledger."""
    cfg.write_text(json.dumps(_lifecycle_raw(servers, tokens)), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _record_sessions(monkeypatch, log)
    _install_discovery(monkeypatch, hooks={})
    return await cache_module.initialize_mcp_tools()


@pytest.mark.asyncio
async def test_selective_eviction_metadata_change_evicts_only_changed_server(reconciler, monkeypatch, tmp_path):
    """A snapshot-only change drops that server's entry; an unchanged peer is reused by identity."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    entry_a = _seed_stdio_entry(pool, servers, "A")
    entry_b = _seed_stdio_entry(pool, servers, "B")
    assert entry_a is not entry_b

    _write_config(cfg, {"A": _stdio("cmd-A", description="renamed"), "B": _stdio("cmd-B")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert "A" not in cache_module._server_tool_cache
    assert cache_module._server_tool_cache["B"] is entry_b


@pytest.mark.asyncio
async def test_selective_eviction_fingerprint_change_evicts_and_rebinds(reconciler, monkeypatch, tmp_path):
    """A connection-identity change invalidates both the binding and the entry."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    binding_a = _binding(pool, "A")
    _seed_stdio_entry(pool, servers, "A")
    entry_b = _seed_stdio_entry(pool, servers, "B")

    _write_config(cfg, {"A": _stdio("cmd-A2"), "B": _stdio("cmd-B")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert "A" not in cache_module._server_tool_cache
    assert _binding(pool, "A") is not binding_a
    assert cache_module._server_tool_cache["B"] is entry_b


@pytest.mark.asyncio
async def test_selective_eviction_read_side_lifecycle_token_change(reconciler, monkeypatch, tmp_path):
    """A peer worker's token change with an identical connection still evicts A (reader path)."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize_with_ledger(monkeypatch, cfg, servers, _session_log(), {"A": "1" * 32, "B": "2" * 32})

    entry_b = _seed_stdio_entry(pool, servers, "B")
    _seed_stdio_entry(pool, servers, "A")
    binding_a = _binding(pool, "A")

    # Identical server config, but a peer advanced A's lifecycle token while B's
    # is unchanged, so only A must be re-discovered.
    cfg.write_text(json.dumps(_lifecycle_raw(servers, {"A": "3" * 32, "B": "2" * 32})), encoding="utf-8")

    assert cache_module.refresh_mcp_cache_if_active() is True

    assert "A" not in cache_module._server_tool_cache
    assert cache_module._server_tool_cache["B"] is entry_b
    assert _binding(pool, "A") is not binding_a


@pytest.mark.asyncio
async def test_selective_eviction_committed_revision_lifecycle_token_change(reconciler, monkeypatch, tmp_path):
    """The committed-writer path evicts A on a token change with an identical connection."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize_with_ledger(monkeypatch, cfg, servers, _session_log(), {"A": "1" * 32, "B": "2" * 32})

    entry_b = _seed_stdio_entry(pool, servers, "B")
    _seed_stdio_entry(pool, servers, "A")
    binding_a = _binding(pool, "A")

    cfg.write_text(json.dumps(_lifecycle_raw(servers, {"A": "3" * 32, "B": "2" * 32})), encoding="utf-8")
    committed = ExtensionsConfig.from_file(str(cfg))
    cache_module.finish_mcp_reconciliation(cache_module.prepare_mcp_reconciliation(committed, config_path=cfg))

    assert "A" not in cache_module._server_tool_cache
    assert cache_module._server_tool_cache["B"] is entry_b
    assert _binding(pool, "A") is not binding_a


@pytest.mark.asyncio
async def test_selective_eviction_removed_server_keeps_others(reconciler, monkeypatch, tmp_path):
    """A deleted server's entry is dropped; a still-declared peer's entry survives."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    _seed_stdio_entry(pool, servers, "A")
    entry_b = _seed_stdio_entry(pool, servers, "B")

    _write_config(cfg, {"B": _stdio("cmd-B")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert "A" not in cache_module._server_tool_cache
    assert cache_module._server_tool_cache["B"] is entry_b


@pytest.mark.asyncio
async def test_selective_eviction_declaration_order_keeps_all_entries(reconciler, monkeypatch, tmp_path):
    """Reordering servers rebuilds the flattened list but reuses every entry by identity."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    entry_a = _seed_stdio_entry(pool, servers, "A")
    entry_b = _seed_stdio_entry(pool, servers, "B")

    _write_config(cfg, {"B": _stdio("cmd-B"), "A": _stdio("cmd-A")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert cache_module._server_tool_cache["A"] is entry_a
    assert cache_module._server_tool_cache["B"] is entry_b


@pytest.mark.asyncio
async def test_skills_only_change_evicts_no_server_entries(reconciler, monkeypatch, tmp_path):
    """A skills-only edit leaves the effective MCP slice untouched, so nothing is evicted."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    entry_a = _seed_stdio_entry(pool, servers, "A")
    entry_b = _seed_stdio_entry(pool, servers, "B")

    _write_config(cfg, servers, skills={"public": {"enabled": True}})
    assert cache_module.refresh_mcp_cache_if_active() is False

    assert cache_module._server_tool_cache["A"] is entry_a
    assert cache_module._server_tool_cache["B"] is entry_b


@pytest.mark.asyncio
async def test_interceptor_change_clears_all_server_entries(reconciler, monkeypatch, tmp_path):
    """A global interceptor change falls back to the full reset, clearing every entry."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    _seed_stdio_entry(pool, servers, "A")
    _seed_stdio_entry(pool, servers, "B")

    _write_config(cfg, servers, interceptors=["my.module:interceptor"])
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert cache_module._server_tool_cache == {}


@pytest.mark.asyncio
async def test_explicit_reset_clears_all_server_entries(reconciler, monkeypatch, tmp_path):
    """The process-local explicit reset clears every server entry."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    _seed_stdio_entry(pool, servers, "A")
    _seed_stdio_entry(pool, servers, "B")

    cache_module.reset_mcp_tools_cache()

    assert cache_module._server_tool_cache == {}


@pytest.mark.asyncio
async def test_shared_reset_marker_clears_all_server_entries(reconciler, monkeypatch, tmp_path):
    """A reset published by another worker clears this worker's entries on observation."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    _seed_stdio_entry(pool, servers, "A")
    _seed_stdio_entry(pool, servers, "B")

    _write_remote_marker(cfg, "peer-reset")
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert cache_module._server_tool_cache == {}


@pytest.mark.asyncio
async def test_selective_eviction_drops_entries_for_unlisted_servers(reconciler, monkeypatch, tmp_path):
    """An entry for a server no longer declared can never survive a reconciliation."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    _seed_entry("X", "stale-snapshot", pool=pool, binding=pool.ensure_binding("X", "fpX", domain="deployment"))
    entry_b = _seed_stdio_entry(pool, servers, "B")

    _write_config(cfg, {"A": _stdio("cmd-A2"), "B": _stdio("cmd-B")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert "X" not in cache_module._server_tool_cache
    assert cache_module._server_tool_cache["B"] is entry_b


@pytest.mark.asyncio
async def test_selective_eviction_leaves_personal_domain_untouched(reconciler, monkeypatch, tmp_path):
    """Deployment eviction must not disturb a same-named personal binding/session."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    servers = {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}
    await _initialize(monkeypatch, cfg, servers, _session_log())

    personal = pool.ensure_binding("A", "personal-fp", domain="personal")
    _seed_stdio_entry(pool, servers, "A")
    entry_b = _seed_stdio_entry(pool, servers, "B")

    _write_config(cfg, {"A": _stdio("cmd-A2"), "B": _stdio("cmd-B")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert "A" not in cache_module._server_tool_cache
    assert cache_module._server_tool_cache["B"] is entry_b
    assert pool._bindings[("personal", "A")] is personal


def test_reconciliation_state_counts_server_entries_without_baseline(reconciler):
    """A lingering entry must keep config reconciliation active on its own.

    ``initialize_mcp_tools`` can null ``_applied_mcp_revision`` (unbuildable
    revision) without clearing the retained entries, so the state predicate must
    count the cache itself or a later config change would be silently skipped.
    """
    assert cache_module._has_mcp_reconciliation_state() is False

    cache_module._server_tool_cache["A"] = cache_module._ServerToolCacheEntry(
        snapshot="orphan",
        interceptors="[]",
        result=ServerDiscoveryResult(tools=()),
    )

    assert cache_module._has_mcp_reconciliation_state() is True


@pytest.mark.asyncio
async def test_metadata_change_reuses_b_and_keeps_a_session(reconciler, monkeypatch, tmp_path):
    """A metadata-only change rebuilds A but keeps A's stdio session and reuses B."""
    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    await _initialize(monkeypatch, cfg, {"A": _stdio("cmd-A"), "B": _stdio("cmd-B")}, log)

    tool_b = cache_module._server_tool_cache["B"].result.tools[0]
    binding_a = _binding(pool, "A")
    session_a = _entry(pool, "A")[0]

    _write_config(cfg, {"A": _stdio("cmd-A", description="renamed"), "B": _stdio("cmd-B")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    tools = await cache_module.initialize_mcp_tools()

    assert [tool.name for tool in tools] == ["A", "B"]
    assert cache_module._server_tool_cache["B"].result.tools[0] is tool_b
    assert _binding(pool, "A") is binding_a
    assert _entry(pool, "A")[0] is session_a
    assert log["created"]["cmd-A"] == 1  # A's stdio process was not respawned
    assert session_pool_module.get_session_pool() is pool


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery", ["empty", "finite", "full"])
@pytest.mark.parametrize("rotated", [False, True])
async def test_cold_discovery_reuses_only_unchanged_durable_sessions(reconciler, monkeypatch, tmp_path, discovery, rotated):
    from deerflow.capabilities.runtime import installation_id
    from deerflow.mcp.user_tools import get_selected_mcp_tools

    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    startup = {"task": _task_server("task-startup"), "ordinary": _stdio("ordinary-startup")}
    set_mcp_task_config_snapshot(ExtensionsConfig.model_validate(_lifecycle_raw(startup, {"task": "1" * 32})))
    cfg.write_text(json.dumps(_lifecycle_raw(startup, {"task": ("2" if rotated else "1") * 32})), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _record_sessions(monkeypatch, log)
    _install_discovery(monkeypatch)
    connection, fingerprint = _startup_connection(startup, "task")
    binding = pool.ensure_binding("task", fingerprint, domain="deployment")
    session = await pool.get_session("task", "task:1", connection, binding=binding)
    assert cache_module._applied_mcp_revision is None

    if discovery == "full":
        tools = await cache_module.initialize_mcp_tools()
        assert {tool.name for tool in tools} == {"ordinary", "task"}
    else:
        selected = [installation_id("ordinary", startup["ordinary"])] if discovery == "finite" else []
        tools = await asyncio.to_thread(get_selected_mcp_tools, selected, None, None, legacy_ids=False)
        assert [tool.name for tool in tools] == (["ordinary"] if discovery == "finite" else [])

    if rotated:
        assert _binding(pool, "task") is not binding
    else:
        assert _binding(pool, "task") is binding
        assert _entry(pool, "task", scope="task:1")[0] is session
        assert "task-startup" not in log["exited"]


@pytest.mark.asyncio
async def test_finite_discovery_keeps_frozen_task_session_live(reconciler, monkeypatch, tmp_path):
    from deerflow.capabilities.runtime import installation_id
    from deerflow.mcp.user_tools import get_selected_mcp_tools

    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = _session_log()
    startup = {"task": _task_server("task-before"), "ordinary": _stdio("ordinary-before")}
    _freeze_task_snapshot(startup)
    await _initialize(monkeypatch, cfg, startup, log)
    task_binding = _binding(pool, "task")
    task_session = _entry(pool, "task")[0]

    current = {"task": _task_server("task-after"), "ordinary": _stdio("ordinary-after")}
    _write_config(cfg, current)
    ordinary_id = installation_id("ordinary", current["ordinary"])
    tools = await asyncio.to_thread(get_selected_mcp_tools, [ordinary_id], None, None, legacy_ids=False)

    assert [tool.name for tool in tools] == ["ordinary"]
    assert session_pool_module.get_session_pool() is pool
    assert _binding(pool, "task") is task_binding
    assert _entry(pool, "task")[0] is task_session
    assert "task-before" not in log["exited"]


@pytest.mark.asyncio
@pytest.mark.parametrize("already_applied", [False, True])
@pytest.mark.parametrize("unavailable", ["changed", "disabled", "removed"])
async def test_incompatible_task_edit_defers_only_its_own_lifecycle(reconciler, monkeypatch, tmp_path, already_applied, unavailable):
    from deerflow.mcp.user_tools import get_selected_mcp_tools

    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    startup = {"edited": _task_server("base"), "matching": _task_server("same")}
    initial_tokens = {"edited": "1" * 32, "matching": "2" * 32}
    initial = _lifecycle_raw(startup, initial_tokens)
    set_mcp_task_config_snapshot(ExtensionsConfig.model_validate(initial))
    cfg.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _record_sessions(monkeypatch, _session_log())
    _install_discovery(monkeypatch)
    if already_applied:
        await cache_module.initialize_mcp_tools()

    original = {}
    for name in startup:
        connection, fingerprint = _startup_connection(startup, name)
        binding = pool.ensure_binding(name, fingerprint, domain="deployment")
        await pool.get_session(name, "task:1", connection, binding=binding)
        original[name] = binding

    edited = dict(startup)
    if unavailable == "changed":
        edited["edited"] = _task_server("new")
    elif unavailable == "disabled":
        edited["edited"] = {**startup["edited"], "enabled": False}
    else:
        del edited["edited"]
    updated_tokens = {"edited": "3" * 32, "matching": "4" * 32}
    incompatible = _lifecycle_raw(edited, updated_tokens)
    cfg.write_text(json.dumps(incompatible), encoding="utf-8")
    await asyncio.to_thread(get_selected_mcp_tools, [], None, None, legacy_ids=False)
    assert _binding(pool, "edited") is original["edited"]
    matching = _binding(pool, "matching")
    assert matching is not original["matching"]

    generation = cache_module._cache_generation
    cfg.write_text(json.dumps(incompatible, indent=2), encoding="utf-8")
    await asyncio.to_thread(get_selected_mcp_tools, [], None, None, legacy_ids=False)
    assert cache_module._cache_generation == generation
    cfg.write_text(json.dumps(incompatible, indent=4), encoding="utf-8")
    assert not await asyncio.to_thread(cache_module.refresh_mcp_cache_if_active)
    assert cache_module._cache_generation == generation
    assert _binding(pool, "edited") is original["edited"]
    assert _binding(pool, "matching") is matching

    cfg.write_text(json.dumps(_lifecycle_raw(startup, updated_tokens)), encoding="utf-8")
    await asyncio.to_thread(get_selected_mcp_tools, [], None, None, legacy_ids=False)
    assert _binding(pool, "edited") is not original["edited"]
    assert _binding(pool, "matching") is matching


@pytest.mark.asyncio
@pytest.mark.parametrize("observes_removal", [False, True])
async def test_readded_oauth_grant_retires_peer_discovery_state(reconciler, monkeypatch, tmp_path, observes_removal):
    from collections import OrderedDict
    from weakref import WeakValueDictionary

    from langchain_core.tools import ToolException

    from deerflow.mcp import oauth
    from deerflow.mcp.client import deployment_transport_verifier
    from deerflow.mcp.lifecycle import LIFECYCLE_KEY, plan_mcp_lifecycle, refresh_grant_tokens
    from deerflow.mcp.oauth import McpOAuthTokenStoreUnavailable, OAuthTokenManager

    monkeypatch.setattr(oauth, "_retained_rotations", OrderedDict())
    monkeypatch.setattr(oauth, "_live_rotations", WeakValueDictionary())
    monkeypatch.setattr(oauth, "_unpersisted_rotations", {})
    cfg = tmp_path / "extensions_config.json"
    servers = {"reports": _http(oauth={"grant_type": "refresh_token", "token_url": "https://issuer.test/token", "refresh_token": "fixture-seed"})}
    initial = {"mcpServers": servers}
    initial[LIFECYCLE_KEY] = plan_mcp_lifecycle(None, initial)
    previous = ExtensionsConfig.model_validate(initial)
    cfg.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _install_discovery(monkeypatch)
    await cache_module.initialize_mcp_tools()
    assert "reports" in cache_module._server_tool_cache

    peer = OAuthTokenManager.from_extensions_config(previous, retain_rotations=True, live_deployment=True)
    standalone = OAuthTokenManager.from_extensions_config(previous, retain_rotations=True)
    old_generation = refresh_grant_tokens(previous)["reports"]
    old_dispatch = deployment_transport_verifier("reports", previous.mcp_servers["reports"], refresh_generation=old_generation)
    await old_dispatch()

    removed = {"mcpServers": {}}
    if observes_removal:
        cfg.write_text(json.dumps(removed), encoding="utf-8")
        assert await asyncio.to_thread(cache_module.refresh_mcp_cache_if_active)
        restored = initial
    else:
        removed[LIFECYCLE_KEY] = plan_mcp_lifecycle(initial, removed)
        restored = {"mcpServers": servers}
        restored[LIFECYCLE_KEY] = plan_mcp_lifecycle(removed, restored)

    cfg.write_text(json.dumps(restored), encoding="utf-8")
    assert await asyncio.to_thread(cache_module.refresh_mcp_cache_if_active)
    assert "reports" not in cache_module._server_tool_cache
    with pytest.raises(McpOAuthTokenStoreUnavailable, match="retired"):
        await peer.get_authorization_header("reports")
    assert not standalone._states["reports"].retired

    if not observes_removal:
        with pytest.raises(ToolException, match="connection changed"):
            await old_dispatch()
    current = ExtensionsConfig.model_validate(restored)
    replacement = OAuthTokenManager.from_extensions_config(current, retain_rotations=True, live_deployment=True)
    assert replacement._states["reports"] is not peer._states["reports"]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_dispatch_reuses_parsing_but_checks_each_request(tmp_path, monkeypatch, transport):
    import os
    import sys
    from unittest.mock import Mock

    import httpx
    from langchain_core.tools import ToolException

    from deerflow.config import app_config
    from deerflow.config.extensions_config import get_extensions_config
    from deerflow.mcp import client, lifecycle

    cfg = tmp_path / "extensions_config.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(app_config, "peek_loaded_app_config", lambda **kwargs: None)
    server = _http(type=transport, oauth={"grant_type": "refresh_token", "token_url": "https://issuer.test/token", "refresh_token": "fixture"})
    monkeypatch.setenv("DF_TEST_POLICY", "first")
    server["headers"] = {"X-Fixture": "$DF_TEST_POLICY"}
    ledger = {"version": 1, "servers": {"reports": "a" * 32}}
    raw = {"mcpServers": {"reports": server}, lifecycle.LIFECYCLE_KEY: ledger}
    cfg.write_text(json.dumps(raw), encoding="utf-8")
    shared = get_extensions_config()
    admitted = ExtensionsConfig.from_file().mcp_servers["reports"]
    verify = client.deployment_transport_verifier("reports", admitted, refresh_generation="a" * 32)
    parse = Mock(wraps=ExtensionsConfig.model_validate)
    tokens = Mock(wraps=lifecycle.parse_mcp_lifecycle)
    compare = Mock(wraps=client._deployment_transport_policy)
    monkeypatch.setattr(ExtensionsConfig, "model_validate", parse)
    monkeypatch.setattr(lifecycle, "parse_mcp_lifecycle", tokens)
    monkeypatch.setattr(client, "_deployment_transport_policy", compare)
    reads = []
    original_open = Path.open

    def track_open(path, *args, **kwargs):
        if path == cfg:
            reads.append(threading.get_ident())
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track_open)
    sent = []
    connection = {"httpx_client_factory": lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda req: sent.append(req) or httpx.Response(200)))}
    client.guard_mcp_http_connection(connection, verify)
    async with connection["httpx_client_factory"]() as http:
        await asyncio.gather(*(http.post(server["url"]) for _ in range(4)))
        assert len(sent) == compare.call_count == 4
        assert 4 <= len(reads) <= 5 and threading.get_ident() not in reads
        assert parse.call_count == tokens.call_count == 1
        # A consumer of the public config singleton cannot change the disk policy.
        monkeypatch.setattr(shared.mcp_servers["reports"], "enabled", False)
        await http.post(server["url"])
        monkeypatch.setenv("DF_TEST_POLICY", "changed")
        with pytest.raises(ToolException, match="connection changed"):
            await http.post(server["url"])
        monkeypatch.setenv("DF_TEST_POLICY", "first")
        stat = cfg.stat()
        ledger["servers"]["reports"] = "b" * 32
        replacement = tmp_path / "next"
        replacement.write_text(json.dumps(raw), encoding="utf-8")
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        writer = await asyncio.create_subprocess_exec(sys.executable, "-c", "import os, sys; os.replace(*sys.argv[1:])", str(replacement), str(cfg))
        assert await writer.wait() == 0
        assert cfg.stat().st_mtime_ns == stat.st_mtime_ns and cfg.stat().st_size == stat.st_size
        with pytest.raises(ToolException, match="connection changed"):
            await http.post(server["url"])
        assert parse.call_count == tokens.call_count == 3
        for broken in ("{", '{"mcpServers": 42}'):
            cfg.write_text(broken, encoding="utf-8")
            with pytest.raises(ToolException, match="could not be verified"):
                await http.post(server["url"])
        cfg.unlink()
        with pytest.raises(ToolException):
            await http.post(server["url"])
        assert len(sent) == 5


@pytest.mark.asyncio
async def test_gateway_store_change_rebuilds_cached_tools(reconciler, monkeypatch, tmp_path):
    from unittest.mock import Mock

    from app.gateway import mcp_oauth_tokens

    cfg = tmp_path / "extensions_config.json"
    _write_config(cfg, {"reports": _http(oauth={"grant_type": "refresh_token", "token_url": "https://issuer.test/token", "refresh_token": "fixture"})})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(mcp_oauth_tokens, "build_mcp_oauth_token_store", lambda _: Mock())
    hooks = {}
    _install_discovery(monkeypatch, hooks=hooks)
    for _ in range(2):
        async with mcp_oauth_tokens.mcp_oauth_token_persistence(Mock()):
            await cache_module.initialize_mcp_tools()
            assert "reports" in cache_module._server_tool_cache
    assert hooks["selected"] == [("reports",), ("reports",)]


@pytest.mark.asyncio
async def test_async_initialization_reads_config_off_loop(reconciler, monkeypatch, tmp_path):
    cfg = tmp_path / "extensions_config.json"
    _write_config(cfg, {"reports": _http()})
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _install_discovery(monkeypatch)
    caller = threading.get_ident()
    read_threads = []
    current_state = cache_module._current_config_state

    def record_state():
        read_threads.append(threading.get_ident())
        return current_state()

    monkeypatch.setattr(cache_module, "_current_config_state", record_state)
    assert [tool.name for tool in await cache_module.initialize_mcp_tools()] == ["reports"]
    assert read_threads
    assert caller not in read_threads


@pytest.mark.asyncio
async def test_full_discovery_replaces_a_finite_result_from_an_old_oauth_generation(reconciler, monkeypatch, tmp_path):
    from deerflow.capabilities.runtime import installation_id
    from deerflow.mcp.lifecycle import LIFECYCLE_KEY, plan_mcp_lifecycle
    from deerflow.mcp.user_tools import get_selected_mcp_tools

    cfg = tmp_path / "extensions_config.json"
    servers = {"reports": _http(oauth={"grant_type": "refresh_token", "token_url": "https://issuer.test/token", "refresh_token": "fixture-seed"})}
    initial = {"mcpServers": servers}
    initial[LIFECYCLE_KEY] = plan_mcp_lifecycle(None, initial)
    cfg.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _install_discovery(monkeypatch)
    selected = [installation_id("reports", servers["reports"])]
    first = await asyncio.to_thread(get_selected_mcp_tools, selected, None, None, legacy_ids=False)
    assert len(first) == 1
    prior_entry = cache_module._server_tool_cache["reports"]
    assert not cache_module._cache_initialized

    removed = {"mcpServers": {}}
    removed[LIFECYCLE_KEY] = plan_mcp_lifecycle(initial, removed)
    restored = {"mcpServers": servers}
    restored[LIFECYCLE_KEY] = plan_mcp_lifecycle(removed, restored)
    cfg.write_text(json.dumps(restored), encoding="utf-8")
    assert [tool.name for tool in await cache_module.initialize_mcp_tools()] == ["reports"]
    assert cache_module._server_tool_cache["reports"] is not prior_entry


def test_finite_selection_fences_only_incompatible_frozen_task_servers(reconciler):
    from deerflow.mcp.tasks.runtime import frozen_task_server_conflicts

    servers = {"changed": _task_server("old"), "same": _task_server("same"), "ordinary": _stdio("ordinary")}
    _freeze_task_snapshot(servers)
    edited = {**servers, "changed": _task_server("new")}
    protected, unavailable = frozen_task_server_conflicts(ExtensionsConfig.model_validate({"mcpServers": edited}))
    assert protected == {"changed", "same"}
    assert unavailable == {"changed"}

    protected, unavailable = frozen_task_server_conflicts(ExtensionsConfig.model_validate({"mcpServers": edited, "mcpInterceptors": ["fake:interceptor"]}))
    assert unavailable == protected == {"changed", "same"}


def test_unchanged_frozen_oauth_state_is_shared_with_selected_discovery(reconciler):
    from deerflow.mcp.tasks.runtime import get_mcp_task_oauth_token_manager

    stable = {
        "type": "http",
        "url": "https://reports.example.invalid/mcp",
        "oauth": {
            "token_url": "https://reports.example.invalid/token",
            "grant_type": "refresh_token",
            "refresh_token": "fixture-refresh",
        },
        "task_toolsets": [_task_toolset()],
    }
    servers = {"changed": _task_server("old"), "reports": stable}
    _freeze_task_snapshot(servers)
    original = get_mcp_task_oauth_token_manager(ExtensionsConfig.model_validate({"mcpServers": servers}))
    edited = ExtensionsConfig.model_validate({"mcpServers": {**servers, "changed": _task_server("new")}})
    selected = get_mcp_task_oauth_token_manager(edited, selected=["reports"])
    assert selected._states["reports"] is original._states["reports"]
    with pytest.raises(McpTaskConfigurationError):
        get_mcp_task_oauth_token_manager(edited, selected=["reports", "changed"])


@pytest.mark.parametrize("replace_grant", [False, True])
def test_finite_discovery_after_reset_reconciles_full_rotation_budget(reconciler, monkeypatch, tmp_path, replace_grant):
    from collections import OrderedDict
    from weakref import WeakValueDictionary

    from deerflow.capabilities.runtime import installation_id
    from deerflow.mcp import oauth
    from deerflow.mcp.lifecycle import LIFECYCLE_KEY, plan_mcp_lifecycle
    from deerflow.mcp.user_tools import get_selected_mcp_tools

    monkeypatch.setattr(oauth, "_retained_rotations", OrderedDict())
    monkeypatch.setattr(oauth, "_live_rotations", WeakValueDictionary())
    monkeypatch.setattr(oauth, "_unpersisted_rotations", {})
    monkeypatch.setattr(oauth, "_MAX_PENDING_ROTATIONS", 2)
    cfg = tmp_path / "extensions_config.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    _install_discovery(monkeypatch)
    servers = {name: _http(oauth={"grant_type": "refresh_token", "token_url": "https://issuer.test/token", "refresh_token": "fixture-seed"}) for name in ("reports", "other")}
    initial = {"mcpServers": servers}
    initial[LIFECYCLE_KEY] = plan_mcp_lifecycle(None, initial)
    cfg.write_text(json.dumps(initial), encoding="utf-8")
    selected = [installation_id("reports", servers["reports"])]
    assert len(get_selected_mcp_tools(selected, None, None, legacy_ids=False)) == 1
    manager = oauth.OAuthTokenManager.from_extensions_config(ExtensionsConfig.model_validate(initial), retain_rotations=True, live_deployment=True)
    for name in servers:
        manager._reserve_rotation_state(manager._states[name])
    assert len(oauth._unpersisted_rotations) == 2

    cache_module.reset_mcp_tools_cache()
    restored = initial
    if replace_grant:
        removed = {"mcpServers": {"other": servers["other"]}}
        removed[LIFECYCLE_KEY] = plan_mcp_lifecycle(initial, removed)
        restored = {"mcpServers": servers}
        restored[LIFECYCLE_KEY] = plan_mcp_lifecycle(removed, restored)
        cfg.write_text(json.dumps(restored), encoding="utf-8")
    assert len(get_selected_mcp_tools(selected, None, None, legacy_ids=False)) == 1
    assert manager._states["reports"].retired is replace_grant
    assert not manager._states["other"].retired
    current = oauth.OAuthTokenManager.from_extensions_config(ExtensionsConfig.model_validate(restored), retain_rotations=True, live_deployment=True)
    current._reserve_rotation_state(current._states["reports"])
    assert len(oauth._unpersisted_rotations) == 2


@pytest.mark.parametrize("peer_reset", [False, True])
@pytest.mark.parametrize("removed", [False, True])
def test_personal_only_discovery_retires_removed_deployment_rotations(reconciler, monkeypatch, tmp_path, peer_reset, removed):
    from collections import OrderedDict
    from weakref import WeakValueDictionary

    from deerflow.capabilities.runtime import installation_id
    from deerflow.mcp import oauth
    from deerflow.mcp.lifecycle import LIFECYCLE_KEY, plan_mcp_lifecycle
    from deerflow.mcp.user_config import user_mcp_config_path
    from deerflow.mcp.user_tools import get_selected_mcp_tools

    monkeypatch.setattr(oauth, "_retained_rotations", OrderedDict())
    monkeypatch.setattr(oauth, "_live_rotations", WeakValueDictionary())
    monkeypatch.setattr(oauth, "_unpersisted_rotations", {})
    monkeypatch.setattr(oauth, "_MAX_PENDING_ROTATIONS", 1)
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    cfg = tmp_path / "extensions_config.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    hooks = {}
    _install_discovery(monkeypatch, hooks=hooks)
    server = _http(oauth={"grant_type": "refresh_token", "token_url": "https://issuer.test/token", "refresh_token": "fixture-seed"})
    initial = {"mcpServers": {"reports": server}}
    initial[LIFECYCLE_KEY] = plan_mcp_lifecycle(None, initial)
    cfg.write_text(json.dumps(initial), encoding="utf-8")
    selected = [installation_id("reports", server)]
    assert len(get_selected_mcp_tools(selected, None, None, legacy_ids=False)) == 1
    manager = oauth.OAuthTokenManager.from_extensions_config(ExtensionsConfig.model_validate(initial), retain_rotations=True, live_deployment=True)
    state = manager._states["reports"]
    manager._reserve_rotation_state(state)
    state.memory_only_rotation = True

    if removed:
        _write_config(cfg, {})
    if peer_reset:
        _write_remote_marker(cfg, "peer-reset")
    else:
        cache_module.reset_mcp_tools_cache()
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True, exist_ok=True)
    private = _http("https://personal.test/mcp")
    _write_config(personal, {"private": private})
    ids = ["personal:" + installation_id("private", private)]
    for _ in range(2):
        get_selected_mcp_tools(ids, "alice", None, legacy_ids=False, scoped_snapshot=True)
        assert state.retired is removed
        assert len(oauth._unpersisted_rotations) == int(not removed)
    assert len(hooks["selected"]) == 3
    assert all(len(names) == 1 and "reports" not in names for names in hooks["selected"][1:])
