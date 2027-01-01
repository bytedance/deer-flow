"""Coverage for the per-server MCP discovery cache.

The cache may reuse a server's already-published ``ServerDiscoveryResult`` only
when all of these still hold:

* the server's canonical configuration identity is unchanged
  (``_server_config_snapshot``),
* the normalized global interceptor chain is unchanged, and
* the discovery result is still owned by the pool's *current* session binding
  (``_binding_matches``).

This module covers both the reuse predicates and their use by
``initialize_mcp_tools`` (selection, per-server rediscovery, atomic
publication).

``ServerBinding`` is declared ``eq=False``: two bindings with identical field
values are still distinct objects, and ABA safety depends on comparing object
identity (``pool._binding_is_current``), never dataclass value equality. The
superseded-binding test below would still pass under value equality and is
therefore the load-bearing one.
"""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import threading
from unittest.mock import AsyncMock

import httpx
import pytest
from support.mcp_agent_auth import agent_mcp_transport as agent_mcp_transport
from support.mcp_cache import patch_stdio_transport

from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp import cache as cache_module
from deerflow.mcp import session_pool as session_pool_module
from deerflow.mcp.cache import (
    _AppliedMcpRevision,
    _binding_matches,
    _ServerToolCacheEntry,
)
from deerflow.mcp.client import build_servers_config
from deerflow.mcp.session_pool import MCPSessionPool, normalized_connection_fingerprint
from deerflow.mcp.tools import ServerDiscoveryResult, _discover_server_tools, get_mcp_tools_by_server


def _config(servers: dict[str, dict]) -> ExtensionsConfig:
    return ExtensionsConfig.model_validate({"mcpServers": servers})


def _server(config: ExtensionsConfig, name: str):
    return config.get_enabled_mcp_servers()[name]


def _snapshot(servers: dict[str, dict], name: str) -> str:
    return cache_module._server_config_snapshot(_server(_config(servers), name))


def _pool_with_binding(
    name: str = "A",
    fingerprint: str = "fp",
    domain: str = "deployment",
) -> tuple[MCPSessionPool, object]:
    pool = MCPSessionPool()
    binding = pool.ensure_binding(name, fingerprint, domain=domain)
    return pool, binding


# ---------------------------------------------------------------------------
# Canonical config identity
# ---------------------------------------------------------------------------


def test_server_snapshot_equal_across_transport_alias_and_field_order():
    typed = _snapshot({"A": {"enabled": True, "type": "stdio", "command": "srv", "args": ["x"]}}, "A")
    aliased = _snapshot({"A": {"enabled": True, "transport": "stdio", "command": "srv", "args": ["x"]}}, "A")
    reordered = _snapshot({"A": {"command": "srv", "args": ["x"], "enabled": True, "type": "stdio"}}, "A")

    # ``transport`` is an MCP-spec alias for ``type`` and JSON key order is
    # irrelevant: neither spelling difference may look like a config change.
    assert typed == aliased == reordered


def test_server_snapshot_changes_on_presentation_metadata_change():
    base = _snapshot({"A": {"enabled": True, "type": "stdio", "command": "srv", "description": "one"}}, "A")
    changed = _snapshot({"A": {"enabled": True, "type": "stdio", "command": "srv", "description": "two"}}, "A")

    # Presentation-only fields still change how tools are advertised, so the
    # snapshot must distinguish them (metadata-only updates rebuild the tools).
    assert base != changed


def test_server_snapshot_changes_on_routing_and_connection_change():
    base = _snapshot({"A": {"enabled": True, "type": "stdio", "command": "srv"}}, "A")
    routed = _snapshot({"A": {"enabled": True, "type": "stdio", "command": "srv", "routing": {"mode": "off", "priority": 5}}}, "A")
    reconnected = _snapshot({"A": {"enabled": True, "type": "stdio", "command": "srv2"}}, "A")

    assert base != routed
    assert base != reconnected


def test_server_snapshot_is_stable_string():
    snapshot = _snapshot({"A": {"enabled": True, "type": "http", "url": "https://example.test/mcp"}}, "A")

    assert isinstance(snapshot, str) and snapshot


# ---------------------------------------------------------------------------
# Binding ownership identity
# ---------------------------------------------------------------------------


def test_binding_matches_accepts_http_result_without_pool_or_binding():
    result = ServerDiscoveryResult(tools=(), pool=None, binding=None)

    assert _binding_matches(result, "A", None, None) is True


def test_binding_matches_rejects_http_result_that_carries_ownership():
    pool, binding = _pool_with_binding()

    assert _binding_matches(ServerDiscoveryResult(tools=(), pool=pool, binding=None), "A", None, None) is False
    assert _binding_matches(ServerDiscoveryResult(tools=(), pool=None, binding=binding), "A", None, None) is False
    assert _binding_matches(ServerDiscoveryResult(tools=(), pool=pool, binding=binding), "A", None, None) is False


def test_binding_matches_accepts_current_stdio_binding():
    pool, binding = _pool_with_binding(name="A", fingerprint="fp")
    result = ServerDiscoveryResult(tools=(), pool=pool, binding=binding)

    assert _binding_matches(result, "A", "fp", pool) is True


def test_binding_matches_rejects_foreign_pool():
    pool, binding = _pool_with_binding(name="A", fingerprint="fp")
    foreign = MCPSessionPool()
    result = ServerDiscoveryResult(tools=(), pool=pool, binding=binding)

    assert _binding_matches(result, "A", "fp", foreign) is False
    assert _binding_matches(result, "A", "fp", None) is False


def test_binding_matches_rejects_mismatched_pool_and_binding_handles():
    owner = MCPSessionPool()
    binding = owner.ensure_binding("A", "fp", domain="deployment")
    other_pool = MCPSessionPool()
    # A result whose pool handle disagrees with the binding's owning pool must
    # never be trusted, even when the *passed* pool still considers that exact
    # binding current. This makes the ``result.pool is pool`` guard load-bearing.
    result = ServerDiscoveryResult(tools=(), pool=other_pool, binding=binding)

    assert _binding_matches(result, "A", "fp", owner) is False


def test_binding_matches_rejects_fingerprint_and_name_mismatch():
    pool, binding = _pool_with_binding(name="A", fingerprint="fp")
    result = ServerDiscoveryResult(tools=(), pool=pool, binding=binding)

    assert _binding_matches(result, "A", "other-fp", pool) is False
    assert _binding_matches(result, "B", "fp", pool) is False


def test_binding_matches_rejects_superseded_binding_object_with_same_fingerprint():
    pool = MCPSessionPool()
    stale = pool.ensure_binding("A", "fp", domain="deployment")
    # A cross-worker delete/re-add of an identical server re-epochs the binding
    # to a *new object* carrying the same fingerprint (the ABA case).
    pool.reconcile_bindings({"A": "fp"}, [], domain="deployment", force_rebind=("A",))
    current = pool._bindings[("deployment", "A")]

    assert current is not stale
    assert current.fingerprint == stale.fingerprint

    # The stale object has identical field values but is no longer current, so
    # value equality must never let it through.
    assert _binding_matches(ServerDiscoveryResult(tools=(), pool=pool, binding=stale), "A", "fp", pool) is False
    assert _binding_matches(ServerDiscoveryResult(tools=(), pool=pool, binding=current), "A", "fp", pool) is True


def test_binding_matches_rejects_retired_pool_binding():
    pool, binding = _pool_with_binding(name="A", fingerprint="fp")
    pool.retire_all()
    result = ServerDiscoveryResult(tools=(), pool=pool, binding=binding)

    assert _binding_matches(result, "A", "fp", pool) is False


def test_binding_matches_rejects_personal_domain_binding():
    pool = MCPSessionPool()
    personal = pool.ensure_binding("A", "fp", domain="personal")
    result = ServerDiscoveryResult(tools=(), pool=pool, binding=personal)

    # A deployment discovery may never reuse a same-named personal binding.
    assert _binding_matches(result, "A", "fp", pool) is False


# ---------------------------------------------------------------------------
# Cache entry scaffolding + repr secrecy
# ---------------------------------------------------------------------------


def test_server_tool_cache_starts_as_a_dict():
    assert isinstance(cache_module._server_tool_cache, dict)


def test_server_cache_entry_repr_hides_snapshot_and_ownership_handles():
    pool, binding = _pool_with_binding(name="A", fingerprint="secret-fingerprint")
    entry = _ServerToolCacheEntry(
        snapshot='{"env": {"TOKEN": "super-secret-token"}}',
        interceptors="[]",
        result=ServerDiscoveryResult(tools=(), pool=pool, binding=binding),
    )

    rendered = repr(entry)

    assert "super-secret-token" not in rendered
    assert "secret-fingerprint" not in rendered
    assert "snapshot" not in rendered


def test_applied_revision_repr_hides_resolved_server_snapshots():
    revision = _AppliedMcpRevision(
        effective_snapshot='{"env": {"TOKEN": "super-secret-token"}}',
        interceptors="[]",
        stdio_connections={"A": "digest"},
        lifecycle_tokens={},
        server_snapshots={"A": '{"env": {"TOKEN": "super-secret-token"}}'},
    )

    rendered = repr(revision)

    assert "super-secret-token" not in rendered
    assert "server_snapshots" not in rendered
    assert "effective_snapshot" not in rendered


# ---------------------------------------------------------------------------
# Discovery reuse + atomic publication through ``initialize_mcp_tools``
# ---------------------------------------------------------------------------

_DISCOVERY_MISSING = object()
_DISCOVERY_TRACKED_GLOBALS = (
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


@pytest.fixture()
def discovery_cache(tmp_path, monkeypatch):
    """Isolate cache coordination state, ``_server_tool_cache`` and the pool singleton."""
    saved = {name: getattr(cache_module, name, _DISCOVERY_MISSING) for name in _DISCOVERY_TRACKED_GLOBALS}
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
    cfg = tmp_path / "extensions_config.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    try:
        yield cfg
    finally:
        session_pool_module.reset_session_pool()
        for name, value in saved.items():
            if value is _DISCOVERY_MISSING:
                if hasattr(cache_module, name):
                    delattr(cache_module, name)
            else:
                setattr(cache_module, name, value)


def _stdio(name: str, command: str | None = None, **extra) -> dict:
    return {"enabled": True, "type": "stdio", "command": command or f"cmd-{name}", **extra}


def _write_config(cfg, servers: dict, *, tokens: dict | None = None, interceptors: list[str] | str | None = None) -> None:
    payload: dict = {"mcpServers": servers, "skills": {}}
    if tokens is not None:
        payload["mcpLifecycle"] = {"version": 1, "servers": tokens}
    if interceptors is not None:
        payload["mcpInterceptors"] = interceptors
    cfg.write_text(json.dumps(payload), encoding="utf-8")


class _DevTool:
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<tool {self.name}>"


class _Discovery:
    """Deterministic grouped-discovery stand-in that records per-call selections."""

    def __init__(self, *, empty=(), fail=()) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.before_return: dict[str, object] = {}
        self.empty = set(empty)
        self.fail = set(fail)

    async def __call__(self, *, extensions_config, server_names=None, session_pool=None, personal_user_id=None):
        connections = build_servers_config(extensions_config)
        selected = [name for name in connections if server_names is None or name in set(server_names)]
        self.calls.append(tuple(selected))
        bindings = {}
        for name in selected:
            connection = connections[name]
            if connection.get("transport", "stdio") == "stdio":
                bindings[name] = session_pool.ensure_binding(name, normalized_connection_fingerprint(connection), domain="deployment")
        for name in selected:
            hook = self.before_return.get(name)
            if hook is not None:
                await hook(session_pool)
        groups = {}
        for name in selected:
            if name in self.fail:
                continue
            is_stdio = connections[name].get("transport", "stdio") == "stdio"
            tools = () if name in self.empty else (_DevTool(name),)
            groups[name] = ServerDiscoveryResult(tools=tools, pool=session_pool if is_stdio else None, binding=bindings.get(name))
        return groups


def _install(monkeypatch, discovery: _Discovery) -> _Discovery:
    monkeypatch.setattr("deerflow.mcp.tools.get_mcp_tools_by_server", discovery)
    return discovery


def _names(tools) -> list[str]:
    return [getattr(tool, "name", None) for tool in tools]


def _fingerprint(servers: dict, name: str) -> str:
    return normalized_connection_fingerprint(build_servers_config(ExtensionsConfig.model_validate({"mcpServers": servers}))[name])


def test_user_stdio_without_applied_generation_only_allows_fresh_deployment_bindings(discovery_cache):
    from deerflow.mcp.lifecycle import _stdio_fingerprints

    auth = {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}
    config = _config({name: _stdio(name, user_auth=auth) for name in ("A", "B")})
    pool = session_pool_module.get_session_pool()
    fingerprints = _stdio_fingerprints(config)
    # No publication or on-disk baseline. Only A has an old deployment binding.
    pool.ensure_binding("A", fingerprints["A"], domain="deployment")
    pool.ensure_binding("B", fingerprints["B"], domain="personal")
    assert cache_module.reconcile_user_stdio_servers(config, {"A", "B"}, "alice") == {"B"}


def test_invalid_lifecycle_keeps_resolved_values_out_of_assembly_logs(discovery_cache, monkeypatch, caplog):
    from types import SimpleNamespace

    from deerflow.tools.tools import get_available_tools

    marker = "synthetic-log-marker"
    monkeypatch.setenv("FAKE_MCP_MARKER", marker)
    _write_config(discovery_cache, {"A": _stdio("A")}, tokens={"A": "$FAKE_MCP_MARKER"})
    assert ExtensionsConfig.from_file().model_extra["mcpLifecycle"]["servers"]["A"] == marker
    discovery = _install(monkeypatch, _Discovery())
    status = {}
    with caplog.at_level(logging.WARNING):
        get_available_tools(app_config=SimpleNamespace(tools=[], models=[]), mcp_user_id=None, mcp_discovery_status=status)
    assert status["complete"] is False
    assert not discovery.calls
    assert "mcpLifecycle" in caplog.text
    assert marker not in caplog.text


def _assemble_catalog(config):
    current, tools = cache_module.get_deployment_catalog(config, retry_selection=lambda _: None)
    return cache_module.select_deployment_tools(tools, current, None, retry_missing=True)


@pytest.mark.parametrize("offline", [False, True])
def test_readers_share_one_refresh_after_reinstall(discovery_cache, monkeypatch, offline):
    from concurrent.futures import ThreadPoolExecutor

    servers = {"A": _stdio("A")}
    _write_config(discovery_cache, servers, tokens={"A": "1" * 32})
    config = ExtensionsConfig.from_file()
    discovery = _install(monkeypatch, _Discovery())
    discover = cache_module.get_cached_mcp_tools
    original = discover()
    if offline:
        discovery.fail.add("A")

    def reinstall():
        _write_config(discovery_cache, servers, tokens={"A": "2" * 32})

    readers = threading.Barrier(2, action=reinstall, timeout=10)
    queued = threading.Event()
    wait_for = cache_module._init_condition.wait_for

    def read_before_reinstall():
        tools = discover()
        assert tools is original
        readers.wait()
        return tools

    def observe_wait(*args, **kwargs):
        queued.set()
        return wait_for(*args, **kwargs)

    async def wait_for_peer(_pool):
        await asyncio.to_thread(queued.wait, 10)

    discovery.before_return["A"] = wait_for_peer
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as workers:
        patch.setattr(cache_module, "get_cached_mcp_tools", read_before_reinstall)
        patch.setattr(cache_module._init_condition, "wait_for", observe_wait)
        results = list(workers.map(_assemble_catalog, [config, config]))

    assert queued.is_set()
    assert discovery.calls == [("A",), ("A",)]
    expected = ([], False) if offline else (["A"], True)
    for tools, complete in results:
        assert (_names(tools), complete) == expected
        assert original[0] not in tools
    discovery.fail.clear()
    recovered, complete = _assemble_catalog(ExtensionsConfig.from_file())
    assert complete and _names(recovered) == ["A"]
    assert len(discovery.calls) == (3 if offline else 2)


def test_previous_failure_does_not_mask_reinstall_before_retry(discovery_cache, monkeypatch):
    servers = {"A": _stdio("A"), "B": _stdio("B")}
    _write_config(discovery_cache, servers, tokens={"A": "1" * 32})
    config = ExtensionsConfig.from_file()
    discovery = _install(monkeypatch, _Discovery(fail={"B"}))
    discover = cache_module.get_cached_mcp_tools
    original = discover()
    assert _names(original) == ["A"]

    def reinstall_after_read():
        tools = discover()
        _write_config(discovery_cache, servers, tokens={"A": "2" * 32})
        return tools

    monkeypatch.setattr(cache_module, "get_cached_mcp_tools", reinstall_after_read)
    tools, complete = _assemble_catalog(config)
    assert _names(tools) == ["A"] and tools[0] is not original[0]
    assert not complete
    assert discovery.calls == [("A", "B"), ("A",)]


@pytest.mark.asyncio
async def test_unchanged_server_is_reused_by_identity(discovery_cache, monkeypatch):
    """Changing A re-discovers only A; B keeps its exact tool object and binding."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B")})
    discovery = _install(monkeypatch, _Discovery())

    tools1 = await cache_module.initialize_mcp_tools()
    assert _names(tools1) == ["A", "B"]
    assert discovery.calls == [("A", "B")]
    tool_b = next(tool for tool in tools1 if tool.name == "B")
    pool = session_pool_module.get_session_pool()
    binding_b = pool._bindings[("deployment", "B")]

    _write_config(cfg, {"A": _stdio("A", command="cmd-A2"), "B": _stdio("B")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    tools2 = await cache_module.initialize_mcp_tools()

    assert discovery.calls == [("A", "B"), ("A",)]
    assert _names(tools2) == ["A", "B"]
    assert next(tool for tool in tools2 if tool.name == "B") is tool_b
    assert pool._bindings[("deployment", "B")] is binding_b


@pytest.mark.asyncio
async def test_browser_oauth_server_is_excluded_from_global_discovery_after_toggle(discovery_cache, monkeypatch):
    standard = {"type": "http", "url": "https://tools.example.com/mcp"}
    delegated = {
        **standard,
        "user_oauth": {
            "issuer": "https://auth.example.com",
            "client_id": "deerflow",
            "redirect_uri": "https://app.example.com/api/mcp/user-oauth/callback",
        },
    }
    _write_config(discovery_cache, {"A": standard, "B": _stdio("B"), "C": delegated})
    discovery = _install(monkeypatch, _Discovery())
    original = await cache_module.initialize_mcp_tools()
    assert _names(original) == ["A", "B"]
    assert discovery.calls == [("A", "B")]

    _write_config(discovery_cache, {"A": delegated, "B": _stdio("B"), "C": delegated})
    assert cache_module.refresh_mcp_cache_if_active()
    assert _names(await cache_module.initialize_mcp_tools()) == ["B"]
    assert set(cache_module._server_tool_cache) == {"B"}
    assert discovery.calls == [("A", "B")]

    _write_config(discovery_cache, {"A": delegated, "C": delegated})
    assert cache_module.refresh_mcp_cache_if_active()
    assert await cache_module.initialize_mcp_tools() == []
    assert not cache_module._server_tool_cache
    assert discovery.calls == [("A", "B")]


@pytest.mark.asyncio
async def test_metadata_only_change_rebuilds_only_that_server(discovery_cache, monkeypatch):
    """A presentation-only change rebuilds A but reuses B's entry."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B")})
    discovery = _install(monkeypatch, _Discovery())
    tools1 = await cache_module.initialize_mcp_tools()
    tool_a = next(tool for tool in tools1 if tool.name == "A")
    tool_b = next(tool for tool in tools1 if tool.name == "B")

    _write_config(cfg, {"A": _stdio("A", description="renamed"), "B": _stdio("B")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    tools2 = await cache_module.initialize_mcp_tools()

    assert discovery.calls == [("A", "B"), ("A",)]
    assert next(tool for tool in tools2 if tool.name == "A") is not tool_a
    assert next(tool for tool in tools2 if tool.name == "B") is tool_b


@pytest.mark.asyncio
async def test_lifecycle_token_change_with_identical_connection_rebuilds_only_a(discovery_cache, monkeypatch):
    """A same-fingerprint lifecycle ABA still re-discovers A and reuses B."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B")}, tokens={"A": "1" * 32, "B": "2" * 32})
    discovery = _install(monkeypatch, _Discovery())
    tools1 = await cache_module.initialize_mcp_tools()
    tool_b = next(tool for tool in tools1 if tool.name == "B")

    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B")}, tokens={"A": "3" * 32, "B": "2" * 32})
    assert cache_module.refresh_mcp_cache_if_active() is True
    tools2 = await cache_module.initialize_mcp_tools()

    assert discovery.calls == [("A", "B"), ("A",)]
    assert next(tool for tool in tools2 if tool.name == "B") is tool_b


@pytest.mark.asyncio
async def test_declaration_reorder_rediscovers_nothing(discovery_cache, monkeypatch):
    """Reordering servers only re-flattens; zero discovery calls happen."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B")})
    discovery = _install(monkeypatch, _Discovery())
    tools1 = await cache_module.initialize_mcp_tools()
    tool_a = next(tool for tool in tools1 if tool.name == "A")
    tool_b = next(tool for tool in tools1 if tool.name == "B")

    _write_config(cfg, {"B": _stdio("B"), "A": _stdio("A")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    tools2 = await cache_module.initialize_mcp_tools()

    assert discovery.calls == [("A", "B")]
    assert _names(tools2) == ["B", "A"]
    assert tools2[0] is tool_b and tools2[1] is tool_a


@pytest.mark.asyncio
async def test_failed_discovery_publishes_siblings_without_caching_failure(discovery_cache, monkeypatch):
    """A failed server is absent (not a cached empty success); its sibling still publishes."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B")})
    discovery = _install(monkeypatch, _Discovery())
    await cache_module.initialize_mcp_tools()

    discovery.fail.add("A")
    _write_config(cfg, {"A": _stdio("A", command="cmd-A2"), "B": _stdio("B")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    tools = await cache_module.initialize_mcp_tools()

    assert _names(tools) == ["B"]
    assert "A" not in cache_module._server_tool_cache
    assert "B" in cache_module._server_tool_cache


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_failures", [1, 2], ids=["one-failure", "two-failures"])
@pytest.mark.parametrize("scenario", ["user", "deployment", "ambiguous", "personal-ambiguous", "unrelated", "rebound", "queued-rebound"])
async def test_selected_stdio_recovery_preserves_shared_session(discovery_cache, monkeypatch, selected_failures, scenario):
    """The shared session stays usable across failed discoveries and eventual recovery."""
    from collections import Counter, defaultdict
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import anyio
    from mcp import types
    from mcp.shared.memory import create_client_server_memory_streams
    from mcp.shared.message import SessionMessage

    from deerflow.capabilities.runtime import installation_id
    from deerflow.config.paths import Paths
    from deerflow.mcp.tasks.runtime import McpTaskConfigurationError
    from deerflow.mcp.user_config import user_mcp_config_path
    from deerflow.tools.mcp_metadata import is_mcp_tool
    from deerflow.tools.tools import get_available_tools

    auth = {"user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture"}}} if scenario == "user" else {}
    servers = {"shared": _stdio("shared"), "selected": _stdio("selected", **auth), "other": _stdio("other", **auth)}
    waiter_done = threading.Event()
    wrapping_errors = []
    if scenario == "queued-rebound":
        servers["selected"]["task_toolsets"] = [{"name": "jobs", "submit_tool": "submit", "status_tool": "status", "cancel_tool": "cancel"}]
        initialize = cache_module._initialize_mcp_tools

        async def delay_error(*args):
            try:
                return await initialize(*args)
            except McpTaskConfigurationError:
                # Let the waiter finish before the sync caller handles the wrapping error.
                wrapping_errors.append(await asyncio.to_thread(waiter_done.wait, 5))
                raise

        monkeypatch.setattr(cache_module, "_initialize_mcp_tools", delay_error)
    _write_config(discovery_cache, servers)
    discoveries = Counter()
    injected_errors = Counter()
    server_errors = []
    calls = defaultdict(list)
    started, release = threading.Event(), threading.Event()

    async def serve(name, read, write):
        called = False
        async for message in read:
            request = message.message.root
            if isinstance(request, types.JSONRPCNotification):
                continue
            if request.method == "initialize":
                result = {"protocolVersion": request.params["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": name, "version": "1"}}
            elif request.method == "tools/list":
                # A pooled client also lists tools after its first call to validate the output schema.
                if not called:
                    discoveries[name] += 1
                    if name == "selected" and discoveries[name] == 2:
                        started.set()
                        if not await asyncio.to_thread(release.wait, 20):
                            raise TimeoutError("Timed out waiting to release the second selected discovery")
                    if name == "other" or (name == "selected" and discoveries[name] <= selected_failures):
                        error = types.JSONRPCError(jsonrpc="2.0", id=request.id, error=types.ErrorData(code=-32001, message="offline"))
                        await write.send(SessionMessage(types.JSONRPCMessage(error)))
                        injected_errors[name] += 1
                        continue
                result = {"tools": [{"name": "read", "description": "Read", "inputSchema": {"type": "object", "properties": {}}}]}
            else:
                assert request.method == "tools/call" and request.params["name"] == "read"
                called = True
                calls[name].append(read)
                result = {"content": []}
            response = types.JSONRPCResponse(jsonrpc="2.0", id=request.id, result=result)
            await write.send(SessionMessage(types.JSONRPCMessage(response)))

    async def checked_serve(name, read, write):
        # Discovery tolerates disconnects, so surface failures in the test server separately.
        try:
            await serve(name, read, write)
        except Exception as exc:
            server_errors.append((name, exc))
            raise

    @asynccontextmanager
    async def stdio_client(params):
        async with create_client_server_memory_streams() as (client, server), anyio.create_task_group() as group:
            group.start_soon(checked_serve, params.command.removeprefix("cmd-"), *server)
            try:
                yield client
            finally:
                group.cancel_scope.cancel()

    patch_stdio_transport(monkeypatch, stdio_client)
    monkeypatch.setattr("deerflow.mcp.tools.get_paths", lambda: Paths(discovery_cache.parent))
    monkeypatch.setattr("deerflow.mcp.user_config.get_paths", lambda: Paths(discovery_cache.parent))

    def assemble(*names):
        selected = [installation_id(name, servers[name]) for name in names]
        status = {}
        tools = get_available_tools(app_config=SimpleNamespace(tools=[], models=[]), mcp_plugins=selected, mcp_user_id="alice", mcp_discovery_status=status)
        return [tool for tool in tools if is_mcp_tool(tool)], status["complete"]

    runtime = SimpleNamespace(context={"user_id": "alice", "thread_id": "thread", "thread_incarnation": "inc-1"}, config={})

    async def call_shared(tool):
        before = len(calls["shared"])
        await tool.coroutine(deerflow_runtime=runtime)
        assert len(calls["shared"]) == before + 1
        assert calls["shared"][-1] is calls["shared"][0]
        assert not calls["selected"]

    workers = []

    def start_assembly(*names):
        worker = asyncio.create_task(asyncio.to_thread(assemble, *names))
        workers.append(worker)
        return worker

    pool = session_pool_module.get_session_pool()
    try:
        initial, complete = await asyncio.shield(start_assembly("shared", "selected", "other"))
        assert _names(initial) == ["shared_read"] and complete is False
        assert discoveries == {"shared": 1, "selected": 1, "other": 1}
        assert injected_errors == {"selected": 1, "other": 1}
        await call_shared(initial[0])

        retry = start_assembly("shared", "selected")
        assert await asyncio.to_thread(started.wait, 10)
        async with asyncio.timeout(5):
            peer, complete = await asyncio.shield(start_assembly("shared"))
            assert _names(peer) == ["shared_read"] and complete is True
            await call_shared(peer[0])
        assert not retry.done()
        waiter = None
        ambiguous = scenario in {"ambiguous", "personal-ambiguous"}
        if scenario in {"deployment", "queued-rebound"} or ambiguous:
            queued = threading.Event()
            wait = cache_module._wait_for_initialization

            def observe_wait(*args):
                queued.set()
                return wait(*args)

            monkeypatch.setattr(cache_module, "_wait_for_initialization", observe_wait)
            waiter = start_assembly("shared", "other" if ambiguous else "selected")
            waiter.add_done_callback(lambda _: waiter_done.set())
            assert await asyncio.to_thread(queued.wait, 5)
        if ambiguous:
            duplicate = _stdio("duplicate", enabled=False, capability={"id": installation_id("other", servers["other"])})
            target = user_mcp_config_path("alice") if scenario == "personal-ambiguous" else discovery_cache
            target.parent.mkdir(parents=True, exist_ok=True)
            _write_config(target, {**servers, "duplicate": duplicate} if target == discovery_cache else {"duplicate": duplicate})
        elif scenario == "unrelated":
            _write_config(discovery_cache, {**servers, "other": _stdio("other", description="edited")})
        elif scenario in {"rebound", "queued-rebound"}:
            _write_config(discovery_cache, servers, tokens={"shared": "1" * 32})
        release.set()

        tools, complete = await asyncio.shield(retry)
        if waiter is not None:
            waiting_tools, waiting_complete = await asyncio.shield(waiter)
            if ambiguous:
                assert _names(waiting_tools) == ["shared_read"] and waiting_complete is True
            else:
                assert (waiting_tools, waiting_complete) == (tools, complete)
            if waiting_tools:
                await call_shared(waiting_tools[0])
        assert discoveries == {"shared": 1, "selected": 2, "other": 1}
        assert injected_errors == {"selected": selected_failures, "other": 1}
        assert wrapping_errors == ([True] if scenario == "queued-rebound" and selected_failures == 1 else [])
        if scenario in {"unrelated", "rebound", "queued-rebound"}:
            expected = ["shared_read"] if scenario == "unrelated" else []
            assert _names(tools) == expected and complete is False
            if tools:
                await call_shared(tools[0])
            return
        if selected_failures == 2:
            assert _names(tools) == ["shared_read"] and complete is False
            await call_shared(tools[0])
            tools, complete = await asyncio.shield(start_assembly("shared", "selected"))
            assert discoveries == {"shared": 1, "selected": 3, "other": 1}

        assert _names(tools) == ["shared_read", "selected_read"] and complete is True
        await call_shared(tools[0])
        await tools[1].coroutine(deerflow_runtime=runtime)
        assert len(calls["shared"]) == selected_failures + 2 + int(waiter is not None)
        assert len(calls["selected"]) == 1
        assert not calls["other"]

        if scenario == "deployment":
            from deerflow.mcp import user_tools

            # On the next turn, invalidate the shared binding just as the only
            # remaining retry target becomes ambiguous in the personal config.
            load = user_tools.load_user_mcp_config
            personal = user_mcp_config_path("alice")
            personal.parent.mkdir(parents=True, exist_ok=True)
            duplicate = _stdio("duplicate", enabled=False, capability={"id": installation_id("other", servers["other"])})

            def edit_during_recheck(owner):
                if cache_module._initializing_generation is not None:
                    _write_config(personal, {"duplicate": duplicate})
                    _write_config(discovery_cache, servers, tokens={"shared": "1" * 32})
                return load(owner)

            monkeypatch.setattr(user_tools, "load_user_mcp_config", edit_during_recheck)
            tools, complete = await asyncio.shield(start_assembly("shared", "other"))
            assert personal.exists()
            assert discoveries == {"shared": 1, "selected": selected_failures + 1, "other": 1}
            assert tools == [] and complete is False
    finally:
        # Cancelling a to_thread task cannot stop its thread. Unblock and drain it before closing sessions.
        waiter_done.set()
        release.set()
        await asyncio.gather(*workers, return_exceptions=True)
        await pool.close_all()
        assert not server_errors


@pytest.mark.asyncio
async def test_zero_tool_success_is_cached_and_not_rediscovered(discovery_cache, monkeypatch):
    """A successful zero-tool discovery is cached and reused (not re-requested)."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B")})
    discovery = _install(monkeypatch, _Discovery(empty={"A"}))
    await cache_module.initialize_mcp_tools()

    assert cache_module._server_tool_cache["A"].result.tools == ()

    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B", command="cmd-B2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    tools = await cache_module.initialize_mcp_tools()

    assert discovery.calls == [("A", "B"), ("B",)]
    assert _names(tools) == ["B"]


@pytest.mark.asyncio
async def test_candidate_superseded_by_generation_is_not_published(discovery_cache, monkeypatch):
    """A generation bump mid-discovery discards the whole candidate.

    The trigger invalidates the claim without changing the config bytes or
    retiring the pool, so the generation check is the only guard that can reject
    the candidate (the post-read and binding checks would both still pass).
    """
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A")})
    discovery = _install(monkeypatch, _Discovery())

    async def supersede(_pool):
        with cache_module._init_condition:
            cache_module._invalidate_published_tools_locked()

    discovery.before_return["A"] = supersede
    tools = await cache_module.initialize_mcp_tools()

    assert tools == []
    assert cache_module._cache_initialized is False


@pytest.mark.asyncio
async def test_binding_rotation_during_discovery_discards_candidate(discovery_cache, monkeypatch):
    """A rotated binding for a *reused* sibling fails the whole publication."""
    cfg = discovery_cache
    servers = {"A": _stdio("A"), "B": _stdio("B")}
    _write_config(cfg, servers)
    discovery = _install(monkeypatch, _Discovery())
    await cache_module.initialize_mcp_tools()
    tool_b = cache_module._server_tool_cache["B"].result.tools[0]

    _write_config(cfg, {"A": _stdio("A", command="cmd-A2"), "B": _stdio("B")})
    assert cache_module.refresh_mcp_cache_if_active() is True

    async def rotate_b(pool):
        pool.reconcile_bindings({"B": _fingerprint(servers, "B")}, [], domain="deployment", force_rebind=("B",))

    discovery.before_return["A"] = rotate_b
    tools = await cache_module.initialize_mcp_tools()

    assert tools == []
    assert cache_module._cache_initialized is False
    # The stale B entry must never be re-published.
    assert cache_module._server_tool_cache["B"].result.tools[0] is tool_b


@pytest.mark.asyncio
async def test_explicit_reset_forces_full_rediscovery(discovery_cache, monkeypatch):
    """An explicit reset clears entries so the next init discovers every server again."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B")})
    discovery = _install(monkeypatch, _Discovery())
    await cache_module.initialize_mcp_tools()

    cache_module.reset_mcp_tools_cache()
    await cache_module.initialize_mcp_tools()

    assert discovery.calls == [("A", "B"), ("A", "B")]


@pytest.mark.asyncio
async def test_cancelled_initializer_releases_claim(discovery_cache, monkeypatch):
    """Cancelling mid-discovery releases the claim so the next initializer proceeds."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A")})
    discovery = _install(monkeypatch, _Discovery())

    entered = asyncio.Event()
    release = asyncio.Event()

    async def gate(_pool):
        entered.set()
        await release.wait()

    discovery.before_return["A"] = gate
    task = asyncio.create_task(cache_module.initialize_mcp_tools())
    await asyncio.wait_for(entered.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cache_module._initializing_generation is None
    assert cache_module._cache_initialized is False

    discovery.before_return.pop("A")
    tools = await cache_module.initialize_mcp_tools()
    assert _names(tools) == ["A"]
    assert cache_module._cache_initialized is True


@pytest.mark.asyncio
async def test_personal_binding_is_never_reused_as_deployment(discovery_cache, monkeypatch):
    """A same-named personal binding must not satisfy the deployment reuse check."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A")})
    discovery = _install(monkeypatch, _Discovery())
    await cache_module.initialize_mcp_tools()

    pool = session_pool_module.get_session_pool()
    personal = pool.ensure_binding("A", "personal-fp", domain="personal")
    binding_a = pool._bindings[("deployment", "A")]

    _write_config(cfg, {"A": _stdio("A", command="cmd-A2")})
    assert cache_module.refresh_mcp_cache_if_active() is True
    await cache_module.initialize_mcp_tools()

    assert discovery.calls == [("A",), ("A",)]
    assert pool._bindings[("personal", "A")] is personal
    assert pool._bindings[("deployment", "A")] is not binding_a


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["queued", "response", "listed"])
async def test_cancelled_discovery_retries_with_one_refresh(discovery_cache, monkeypatch, agent_mcp_transport, phase):
    servers = {name: _http(name) for name in ("slow", "reports")}
    servers["slow"]["oauth"] = {"token_url": "https://slow.test/token", "client_id": "slow", "client_secret": "fixture"}
    servers["reports"]["oauth"] = {"token_url": "https://reports.test/token", "client_id": "reports", "grant_type": "refresh_token", "refresh_token": "seed"}
    config = _config(servers)
    handle = httpx.MockTransport.handle_async_request
    cancelled = asyncio.Event()

    async def respond(self, request):
        if request.url.host == "slow.test" and not cancelled.is_set():
            if phase == "queued":
                asyncio.get_running_loop().call_soon(discovery.cancel)
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        response = await handle(self, request)
        if request.url.host == "reports.test":
            if request.url.path == "/token":
                if sum(form.get("refresh_token") == ["seed"] for form in agent_mcp_transport.token_forms) > 1:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                if phase == "response":
                    discovery.cancel()  # The provider consumed the seed before delivering its response.
                    await cancelled.wait()
                return httpx.Response(200, json={**response.json(), "refresh_token": "next"})
            if request.headers.get("Authorization") != "Bearer reports-token":
                return httpx.Response(401)
        return response

    async def after_discovery(*args, **kwargs):
        name, raw = await _discover_server_tools(*args, **kwargs)
        if name == "reports" and raw is not None and not cancelled.is_set():
            discovery.cancel()
        return name, raw

    if phase == "listed":
        monkeypatch.setattr("deerflow.mcp.tools._discover_server_tools", after_discovery)
    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", respond)
    discovery = asyncio.create_task(get_mcp_tools_by_server(config))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(discovery, 5)
    assert agent_mcp_transport.token_clients == ([] if phase == "queued" else ["reports"])
    assert set(await get_mcp_tools_by_server(config)) == {"slow", "reports"}
    assert [form["refresh_token"] for form in agent_mcp_transport.token_forms if "refresh_token" in form] == [["seed"]]


@pytest.mark.asyncio
async def test_memory_refresh_is_scoped_to_owner_and_connection(discovery_cache, monkeypatch, agent_mcp_transport):
    server = _http("reports")
    server["oauth"] = {"token_url": "https://reports.test/token", "client_id": "reports", "grant_type": "refresh_token", "refresh_token": "seed"}
    config = _config({"reports": server})
    monkeypatch.setattr("deerflow.mcp.user_config.load_user_mcp_config", lambda owner: config.model_copy(deep=True))
    monkeypatch.setattr("deerflow.mcp.personal_access._admin_checker", AsyncMock(return_value=True))
    for owner, count in (("alice", 1), ("bob", 2), (None, 3), ("alice", 3)):
        assert await get_mcp_tools_by_server(config, personal_user_id=owner)
        assert len(agent_mcp_transport.token_forms) == count
    config.mcp_servers["reports"].url += "/new"
    assert await get_mcp_tools_by_server(config, personal_user_id="alice")
    assert len(agent_mcp_transport.token_forms) == 4


@pytest.mark.asyncio
async def test_unchanged_server_oauth_is_not_refetched(discovery_cache, monkeypatch, agent_mcp_transport):
    """Cold discovery overlaps independent servers. A partial reload only contacts the changed one."""
    servers = {name: _http(name) for name in ("slow", "fast", "public")}
    for name in ("slow", "fast"):
        servers[name]["oauth"] = {"token_url": f"https://{name}.test/token", "client_id": name, "client_secret": "fixture"}
    _write_config(discovery_cache, servers)

    agent_mcp_transport.tool_names = ("ping",)
    handle = httpx.MockTransport.handle_async_request
    slow_started = asyncio.Event()
    listed = {name: asyncio.Event() for name in servers}

    async def respond(self, request):
        response = await handle(self, request)
        name = request.url.host.split(".")[0]
        if request.url.path == "/token":
            # Both token requests overlap. Public finishes first, then fast, then slow.
            if name == "slow":
                slow_started.set()
                await listed["fast"].wait()
            else:
                await slow_started.wait()
                await listed["public"].wait()
        elif json.loads(request.content).get("method") == "tools/list":
            listed[name].set()
        return response

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", respond)
    tools = await asyncio.wait_for(cache_module.initialize_mcp_tools(), timeout=5)
    assert sorted(agent_mcp_transport.token_clients) == ["fast", "slow"]
    assert agent_mcp_transport.sessions == [None, "Bearer fast-token", "Bearer slow-token"]
    assert _names(tools) == ["slow_ping", "fast_ping", "public_ping"]

    servers["slow"]["url"] += "/updated"
    _write_config(discovery_cache, servers)
    assert cache_module.refresh_mcp_cache_if_active() is True
    refreshed = await cache_module.initialize_mcp_tools()
    assert sorted(agent_mcp_transport.token_clients) == ["fast", "slow", "slow"]
    assert agent_mcp_transport.sessions == [None, "Bearer fast-token", "Bearer slow-token", "Bearer slow-token"]
    assert _names(refreshed) == _names(tools)
    assert refreshed[1] is tools[1]


def _http(name: str, url: str | None = None) -> dict:
    return {"enabled": True, "type": "http", "url": url or f"https://{name.lower()}.test/mcp"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "before,after,fail_once",
    [
        ([], ["pkg.one:build"], False),
        (["pkg.one:build"], [], False),
        (["pkg.one:build"], ["pkg.two:build"], False),
        (["pkg.one:build", "pkg.two:build"], ["pkg.two:build", "pkg.one:build"], False),
        ("pkg.one:build", ["pkg.one:build"], False),
        ([], ["pkg.one:build"], True),
    ],
    ids=["add", "remove", "replace", "reorder", "equivalent-spelling", "failed-claim-retry"],
)
async def test_claim_time_interceptor_change_rewraps_unchanged_servers(discovery_cache, monkeypatch, before, after, fail_once):
    """A global change between reconciliation and the claim must reach every tool."""
    from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
    from mcp.types import CallToolResult, TextContent, Tool

    cfg = discovery_cache
    servers = {"A": _http("A"), "B": _http("B")}
    _write_config(cfg, servers, interceptors=before)
    discovered: list[str] = []
    invoked: list[tuple[str, str]] = []
    fail_discovery = False

    class OfflineSession:
        async def call_tool(self, name, arguments, **kwargs):
            return CallToolResult(content=[TextContent(type="text", text="ok")])

    class OfflineClient:
        def __init__(self, connections, *, tool_interceptors, **kwargs):
            self.tool_interceptors = tool_interceptors

        async def get_tools(self, *, server_name):
            discovered.append(server_name)
            if fail_discovery:
                raise RuntimeError("offline discovery failure")
            return [
                convert_mcp_tool_to_langchain_tool(
                    OfflineSession(),
                    Tool(name="probe", inputSchema={"type": "object", "properties": {}}),
                    server_name=server_name,
                    tool_interceptors=self.tool_interceptors,
                    tool_name_prefix=True,
                )
            ]

    def resolve_builder(path):
        async def interceptor(request, handler):
            invoked.append((request.server_name, path))
            return await handler(request)

        return lambda: interceptor

    monkeypatch.setattr("langchain_mcp_adapters.client.MultiServerMCPClient", OfflineClient)
    monkeypatch.setattr("deerflow.mcp.tools.resolve_variable", resolve_builder)
    initial_tools = await cache_module.initialize_mcp_tools()
    initial_b = next(tool for tool in initial_tools if tool.name == "B_probe")

    servers["A"] = _http("A", url="https://a.test/changed")
    _write_config(cfg, servers, interceptors=before)
    assert cache_module.refresh_mcp_cache_if_active() is True
    assert "B" in cache_module._server_tool_cache

    real_from_file = ExtensionsConfig.from_file
    change_pending = True

    def change_before_claim(*args, **kwargs):
        nonlocal change_pending
        if change_pending:
            change_pending = False
            _write_config(cfg, servers, interceptors=after)
        return real_from_file(*args, **kwargs)

    monkeypatch.setattr(ExtensionsConfig, "from_file", change_before_claim)
    if fail_once:
        fail_discovery = True
        with pytest.raises(RuntimeError, match="no results"):
            await cache_module.initialize_mcp_tools()
        assert cache_module._initializing_generation is None
        fail_discovery = False

    updated_tools = await cache_module.initialize_mcp_tools()
    for tool in updated_tools:
        await tool.ainvoke({})
    assert invoked == [(name, path) for name in ("A", "B") for path in after]

    repeated_tools = await asyncio.to_thread(cache_module.get_cached_mcp_tools)
    assert all(current is repeated for current, repeated in zip(updated_tools, repeated_tools, strict=True))
    invoked.clear()
    for tool in repeated_tools:
        await tool.ainvoke({})
    assert invoked == [(name, path) for name in ("A", "B") for path in after]

    changed = ([before] if isinstance(before, str) else before) != after
    assert discovered == ["A", "B", *(["A", "B"] if fail_once else []), "A", *(["B"] if changed else [])]
    updated_b = next(tool for tool in updated_tools if tool.name == "B_probe")
    assert (updated_b is initial_b) is (not changed)


@pytest.mark.asyncio
async def test_interceptor_change_without_baseline_drops_retained_entries(discovery_cache, monkeypatch):
    """With no applied baseline, a retained HTTP entry must not outlive an interceptor change."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _http("A")})
    _install(monkeypatch, _Discovery())
    await cache_module.initialize_mcp_tools()
    assert "A" in cache_module._server_tool_cache

    # Conservative state: entries retained but the comparing baseline is gone.
    cache_module._applied_mcp_revision = None
    cache_module._cache_initialized = False

    cfg.write_text(json.dumps({"mcpServers": {"A": _http("A")}, "skills": {}, "mcpInterceptors": ["pkg.mod:build"]}), encoding="utf-8")
    assert cache_module.refresh_mcp_cache_if_active() is True

    assert cache_module._server_tool_cache == {}


def test_shared_reset_counts_retained_entries(discovery_cache):
    """A retained per-server entry must make a shared reset consider local state."""
    pool = session_pool_module.get_session_pool()
    assert cache_module._shared_reset_has_local_state_locked(pool) is False

    cache_module._server_tool_cache["A"] = cache_module._ServerToolCacheEntry(
        snapshot="orphan",
        interceptors="[]",
        result=ServerDiscoveryResult(tools=()),
    )

    assert cache_module._shared_reset_has_local_state_locked(pool) is True


@pytest.mark.asyncio
async def test_total_discovery_failure_does_not_publish_empty_success(discovery_cache, monkeypatch):
    """Every enabled server failing is a phase-level failure, not a cached empty success."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A"), "B": _stdio("B")})
    _install(monkeypatch, _Discovery(fail={"A", "B"}))

    with pytest.raises(RuntimeError):
        await cache_module.initialize_mcp_tools()

    assert cache_module._cache_initialized is False
    assert cache_module._initializing_generation is None
    assert cache_module._server_tool_cache == {}


@pytest.mark.asyncio
async def test_import_failure_after_claim_releases_generation(discovery_cache, monkeypatch):
    """A lazy-import failure must not strand the initialization claim."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _stdio("A")})
    real_import = builtins.__import__

    def failing_import(name, *args, **kwargs):
        if name == "deerflow.mcp.tools":
            raise ImportError("simulated missing adapter module")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", failing_import)

    with pytest.raises(ImportError):
        await cache_module.initialize_mcp_tools()

    assert cache_module._initializing_generation is None


def test_lazy_init_failure_does_not_log_resolved_credentials(discovery_cache, monkeypatch, caplog):
    """A stage-level discovery failure must not print a resolved-credential message."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _http("A")})
    secret = "s3cr3t-pass-123"

    async def boom(*args, **kwargs):
        raise RuntimeError(f"discovery failed for url 'https://alice:{secret}@remote.test/mcp'")

    monkeypatch.setattr("deerflow.mcp.tools.get_mcp_tools_by_server", boom)

    with caplog.at_level(logging.DEBUG):
        assert cache_module.get_cached_mcp_tools() == []

    assert secret not in caplog.text


@pytest.mark.asyncio
async def test_committed_interceptor_change_without_baseline_drops_retained_entries(discovery_cache, monkeypatch):
    """The committed-writer path mirrors the reader's no-baseline interceptor guard."""
    cfg = discovery_cache
    _write_config(cfg, {"A": _http("A")})
    _install(monkeypatch, _Discovery())
    await cache_module.initialize_mcp_tools()
    assert "A" in cache_module._server_tool_cache

    cache_module._applied_mcp_revision = None
    cache_module._cache_initialized = False

    committed = ExtensionsConfig.model_validate({"mcpServers": {"A": _http("A")}, "mcpInterceptors": ["pkg.mod:build"]})
    cache_module.finish_mcp_reconciliation(cache_module.prepare_mcp_reconciliation(committed, config_path=cfg))

    assert cache_module._server_tool_cache == {}
