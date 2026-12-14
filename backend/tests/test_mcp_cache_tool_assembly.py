"""Regressions for MCP cache handling in ``get_available_tools()``."""

import json
import logging
from types import SimpleNamespace

import pytest

from deerflow.tools.tools import get_available_tools


def test_stdio_assembly_uses_explicit_owner_and_keeps_the_deployment_cache_private(monkeypatch):
    from langchain_core.tools import StructuredTool

    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.tools.mcp_metadata import get_mcp_source, tag_mcp_tool

    config = ExtensionsConfig.model_validate({"mcpServers": {"shared": {"type": "stdio", "command": "python", "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "alice-secret", "bob": "bob-secret"}}}}})
    shared_tool = StructuredTool.from_function(lambda: "shared", name="shared_tool", description="Shared tool")
    cache = [shared_tool]
    owners = []

    async def discover(_config, user_id, selected, discovery_status=None):
        owners.append((user_id, selected))
        tool = StructuredTool.from_function(lambda: user_id, name="private_tool", description="Private tool")
        tag_mcp_tool(tool, server_name="shared", transport="stdio")
        return [tool]

    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls, config_path=None: config))
    monkeypatch.setattr("deerflow.mcp.cache.get_cached_mcp_tools", lambda: cache)
    monkeypatch.setattr("deerflow.mcp.user_tools.get_user_mcp_tools", lambda owner: ([], ExtensionsConfig()))
    monkeypatch.setattr("deerflow.mcp.tools.get_user_scoped_stdio_mcp_tools", discover)
    monkeypatch.setattr("deerflow.tools.tools.resolve_variable", lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"))
    monkeypatch.setattr("deerflow.tools.tools.get_app_config", _make_config)

    for owner in ("alice", "bob", "alice"):
        tools = get_available_tools(mcp_user_id=owner)
        private = next(tool for tool in tools if get_mcp_source(tool) and tool.name == "private_tool")
        assert private.invoke({}) == owner
        assert cache == [shared_tool]
    assert owners == [("alice", None), ("bob", None), ("alice", None)]


def _make_config():
    return SimpleNamespace(
        tools=[
            SimpleNamespace(name="bash", group="bash", use="deerflow.sandbox.tools:bash_tool"),
            SimpleNamespace(name="ls", group="file:read", use="tests:ls_tool"),
        ],
        models=[],
        sandbox=SimpleNamespace(use="deerflow.sandbox.local:LocalSandboxProvider", allow_host_bash=False),
        tool_search=SimpleNamespace(enabled=False),
        get_model_config=lambda name: None,
    )


def test_tool_assembly_refreshes_cache_when_no_server_is_enabled(monkeypatch):
    from deerflow.config.extensions_config import ExtensionsConfig

    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: _make_config())
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"),
    )
    monkeypatch.setattr(
        ExtensionsConfig,
        "from_file",
        classmethod(lambda cls, config_path=None: ExtensionsConfig(mcp_servers={}, skills={})),
    )

    calls: list[str] = []
    monkeypatch.setattr(
        "deerflow.mcp.cache.refresh_mcp_cache_if_active",
        lambda: calls.append("refresh") or False,
    )

    get_available_tools(include_mcp=True, subagent_enabled=False)

    assert calls == ["refresh"]


def test_tool_assembly_does_not_leak_credentials_on_malformed_config(monkeypatch, tmp_path, caplog):
    """A malformed config must not echo resolved $VAR secrets into the log."""
    cfg = tmp_path / "extensions_config.json"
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

    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: _make_config())
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"),
    )

    with caplog.at_level(logging.WARNING):
        get_available_tools(include_mcp=True, subagent_enabled=False)

    assert "TOPSECRET123" not in caplog.text
    mcp_records = [record for record in caplog.records if "MCP" in record.getMessage()]
    assert any("Failed to load MCP extensions config" in record.getMessage() for record in mcp_records)
    assert all(record.exc_info is None for record in mcp_records)


def test_tool_assembly_logs_diagnostics_for_non_config_failures(monkeypatch, caplog):
    """Only config-load failures are sanitized; other MCP errors keep diagnostics."""
    from deerflow.config.extensions_config import ExtensionsConfig

    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: _make_config())
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"),
    )
    monkeypatch.setattr(
        ExtensionsConfig,
        "from_file",
        classmethod(
            lambda cls, config_path=None: ExtensionsConfig.model_validate(
                {
                    "mcpServers": {"srv1": {"enabled": True, "type": "stdio", "command": "npx"}},
                    "skills": {},
                }
            )
        ),
    )

    def _boom():
        raise RuntimeError("retired pool close failed: pipe still open")

    monkeypatch.setattr("deerflow.mcp.cache.get_cached_mcp_tools", _boom)

    with caplog.at_level(logging.ERROR):
        get_available_tools(include_mcp=True, subagent_enabled=False)

    assert "retired pool close failed: pipe still open" in caplog.text
    assert any(record.exc_info is not None for record in caplog.records)


@pytest.mark.parametrize(
    "scenario",
    ["reconfigured", "concurrent", "finite-first", "global-first", "unrelated-personal-write", "foreign-personal-binding", "final-catalog-write", "final-personal-write", "reservation-personal-write"],
)
def test_selected_discovery_uses_current_groups(tmp_path, monkeypatch, scenario):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import httpx

    from deerflow.config.app_config import AppConfig
    from deerflow.mcp.cache import reset_mcp_tools_cache
    from deerflow.tools.mcp_metadata import get_mcp_source

    config = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    from deerflow.mcp.user_config import user_mcp_config_path

    personal_file = user_mcp_config_path("alice")
    personal_file.parent.mkdir(parents=True)
    from deerflow.mcp import user_config

    original_load = user_config.load_user_mcp_catalog
    personal_catalog_reads = []

    def record_personal_catalog_read(user_id):
        personal_catalog_reads.append(user_id)
        return original_load(user_id)

    if scenario == "foreign-personal-binding":
        monkeypatch.setattr(user_config, "load_user_mcp_catalog", record_personal_catalog_read)
    entered, resume = Event(), Event()
    contacts = []

    def write_catalog(name):
        servers = {key: {"type": "http", "url": f"https://{key}.example/mcp", "capability": {"id": "chosen" if key == name else "other"}} for key in ("one", "two")}
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")

    def respond(request):
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        if message["method"] == "initialize":
            result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"}}
        else:
            assert message["method"] == "tools/list"
            contacts.append(request.url.host)
            if request.url.host == "one.example":
                entered.set()
                assert resume.wait(15)
            result = {"tools": [{"name": "query", "description": "Query", "inputSchema": {"type": "object", "properties": {}}}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    class Client(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(respond)})

    monkeypatch.setattr(httpx, "AsyncClient", Client)

    def assemble(global_discovery=False, *, legacy=False):
        reference = "chosen" if legacy else "deployment:chosen"
        kwargs = {} if global_discovery else {"mcp_plugins": [reference], "subagent_mcp_legacy_ids": legacy}
        if scenario == "final-personal-write":
            kwargs["mcp_plugins"].append("personal:unselected")
        if scenario == "foreign-personal-binding":
            kwargs.update(mcp_plugins=["chosen", "private"], mcp_personal_owners={"private": "bob"})
        tools = get_available_tools(app_config=config, mcp_user_id="alice", **kwargs)
        return [source["server_name"] for tool in tools if (source := get_mcp_source(tool))]

    write_catalog("one")
    if scenario in {"final-catalog-write", "final-personal-write"}:
        from deerflow.capabilities.runtime import McpCatalog

        original_catalog = McpCatalog.load
        loads = 0

        def change_after_catalog_read(cls, *args, **kwargs):
            nonlocal loads
            catalog = original_catalog(*args, **kwargs)
            loads += 1
            if loads == 2 and scenario == "final-personal-write":
                personal_file.write_text('{"mcpServers":{"unrelated":{"command":"unused"}}}', encoding="utf-8")
            elif loads == 2:
                document = json.loads(path.read_text(encoding="utf-8"))
                document["mcpServers"]["duplicate"] = {"enabled": False, "command": "unused", "capability": {"id": "chosen"}}
                path.write_text(json.dumps(document), encoding="utf-8")
            return catalog

        monkeypatch.setattr(McpCatalog, "load", classmethod(change_after_catalog_read))
    reset_mcp_tools_cache()
    try:
        from deerflow.mcp import cache

        peer = None
        peer_ready = Event()

        reserve = cache._reserve_server_discoveries_locked

        def track_reservation(*args, **kwargs):
            reservation = reserve(*args, **kwargs)
            if reservation is None:
                peer_ready.set()
            return reservation

        monkeypatch.setattr(cache, "_reserve_server_discoveries_locked", track_reservation)

        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(assemble, scenario == "global-first")
            try:
                assert entered.wait(15)
                if scenario == "reconfigured":
                    write_catalog("two")
                elif scenario in {"unrelated-personal-write", "foreign-personal-binding"}:
                    personal_file.write_text('{"mcpServers":{"unrelated":{"command":"unused"}}}', encoding="utf-8")
                elif scenario not in {"final-catalog-write", "final-personal-write"}:
                    peer = pool.submit(assemble, scenario == "finite-first", legacy=scenario == "reservation-personal-write")
                    assert peer_ready.wait(15)
                    if scenario == "reservation-personal-write":
                        personal_file.write_text('{"mcpServers":{"collision":{"command":"unused","enabled":false,"capability":{"id":"chosen"}}}}', encoding="utf-8")
            finally:
                resume.set()
            expected_first = {"reconfigured": ["two"], "global-first": ["one", "two"], "final-catalog-write": []}.get(scenario, ["one"])
            assert pending.result(timeout=15) == expected_first
            if peer is not None:
                expected_peer = {"finite-first": ["one", "two"], "reservation-personal-write": []}.get(scenario, ["one"])
                assert peer.result(timeout=15) == expected_peer
        if scenario == "final-personal-write":
            assert loads == 4

        # Reuse the successful discovery of this revision across assemblies.
        expected = [] if scenario == "final-catalog-write" else ["two"] if scenario == "reconfigured" else ["one"]
        assert assemble() == expected
        assert assemble() == expected
        assert sorted(contacts) == (["one.example", "two.example"] if scenario in {"reconfigured", "finite-first", "global-first"} else ["one.example"])
        assert not personal_catalog_reads
    finally:
        reset_mcp_tools_cache()


def test_selected_discovery_reuses_signed_catalog_across_servers(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from deerflow.capabilities import runtime
    from deerflow.config.app_config import AppConfig
    from deerflow.mcp import cache, tools

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    monkeypatch.setenv("TEST_SELECTION", "first")
    servers = {name: {"type": "http", "url": f"https://{name}.invalid/mcp", "headers": {"X-Fixture": "$TEST_SELECTION"}, "capability": {"id": name}} for name in ("first", "second", "third")}
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    config = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    parse = Mock(wraps=runtime.validate_raw_extensions_config)
    monkeypatch.setattr(runtime, "validate_raw_extensions_config", parse)
    observed = []

    async def discover(config, *, server_names, verify_selection, **kwargs):
        for name in server_names:
            verify_selection()
            observed.append(config.mcp_servers[name].headers["X-Fixture"])
            if observed == ["first"]:
                monkeypatch.setenv("TEST_SELECTION", "second")
            verify_selection()
        return {}

    monkeypatch.setattr(tools, "get_mcp_tools_by_server", discover)
    cache.reset_mcp_tools_cache()
    try:
        # A changed environment without a file revision conflicts with the
        # applied cache snapshot. The old discovery must stop before server two.
        with pytest.raises(cache.McpDiscoveryChanged):
            get_available_tools(app_config=config, mcp_user_id="alice", mcp_plugins=list(servers), subagent_mcp_legacy_ids=False)
        assert observed == ["first"]
        cache.reset_mcp_tools_cache()
        parse.reset_mock()
        get_available_tools(app_config=config, mcp_user_id="alice", mcp_plugins=list(servers), subagent_mcp_legacy_ids=False)
        assert observed == ["first", "second", "second", "second"]
        assert parse.call_count == 2  # initial read and final comparison
    finally:
        cache.reset_mcp_tools_cache()


@pytest.mark.parametrize("owner", ["alice", None], ids=["user-scoped-winner", "ownerless"])
def test_inherited_tool_precedence_keeps_only_eligible_name_winners(tmp_path, monkeypatch, owner):
    from langchain_core.tools import StructuredTool

    from deerflow.config.app_config import AppConfig
    from deerflow.mcp import cache
    from deerflow.mcp.tools import ServerDiscoveryResult
    from deerflow.tools.mcp_metadata import get_mcp_source, is_mcp_tool, tag_mcp_tool

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "shared_a": {"command": "unused", "capability": {"id": "a"}},
                    "shared_b": {"command": "unused", "capability": {"id": "b"}},
                    "user_c": {"command": "unused", "capability": {"id": "c"}, "user_auth": {"env_var": "TOKEN", "users": {"alice": "test-token"}}},
                }
            }
        ),
        encoding="utf-8",
    )
    calls = []

    def discover(config, names, owner_id, *, source, verify_catalog):
        calls.append((names, owner_id))
        results = {}
        for name in names:
            tool = StructuredTool.from_function(lambda: "offline", name="query", description="Read")
            results[name] = ServerDiscoveryResult((tag_mcp_tool(tool, server_name=name, transport="stdio"),))
        return results, cache._cache_generation

    monkeypatch.setattr(cache, "discover_selected_servers", discover)
    app = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    tools = get_available_tools(
        app_config=app,
        mcp_user_id=owner or "",
        mcp_plugins=["b", "c"],
        subagent_mcp_legacy_ids=True,
        mcp_preserve_inherited_names=True,
    )
    assert [get_mcp_source(tool)["server_name"] for tool in tools if is_mcp_tool(tool)] == (["user_c"] if owner else [])
    assert calls == [(["shared_a", "shared_b", "user_c"] if owner else ["shared_a", "shared_b"], owner)]


@pytest.mark.parametrize("mixed", [True, False], ids=["mixed", "personal-only"])
def test_selected_discovery_rejects_results_after_a_reset(tmp_path, monkeypatch, mixed):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import httpx

    from deerflow.config.app_config import AppConfig
    from deerflow.mcp.cache import reset_mcp_tools_cache
    from deerflow.mcp.user_config import user_mcp_config_path
    from deerflow.tools.mcp_metadata import get_mcp_source

    config = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions.json"
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True)
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    path.write_text(json.dumps({"mcpServers": {"work": {"type": "http", "url": "https://work.example/mcp", "capability": {"id": "work"}}}}), encoding="utf-8")
    personal.write_text(json.dumps({"mcpServers": {"mine": {"type": "http", "url": "https://mine.example/mcp", "capability": {"id": "mine"}, "personal_public_network": True}}}), encoding="utf-8")
    entered, resume = Event(), Event()
    contacts = []

    def respond(request):
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        if message["method"] == "initialize":
            result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"}}
        else:
            assert message["method"] == "tools/list"
            contacts.append(request.url.host)
            if request.url.host == "mine.example":
                entered.set()
                assert resume.wait(15)
            result = {"tools": [{"name": "query", "description": "Query", "inputSchema": {"type": "object", "properties": {}}}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    class Client(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(respond)})

    monkeypatch.setattr(httpx, "AsyncClient", Client)

    def assemble():
        selection = ["work", "personal:mine"] if mixed else ["personal:mine"]
        return [source["server_name"] for tool in get_available_tools(app_config=config, mcp_plugins=selection, subagent_mcp_legacy_ids=False, mcp_user_id="alice") if (source := get_mcp_source(tool))]

    if not mixed:
        from deerflow.runtime import user_context

        default = user_mcp_config_path(user_context.DEFAULT_USER_ID)
        default.parent.mkdir(parents=True)
        default.write_bytes(personal.read_bytes())
        with monkeypatch.context() as no_identity:
            no_identity.setattr(user_context, "get_current_user", lambda: None)
            unavailable = get_available_tools(app_config=config, mcp_plugins=["personal:mine"], subagent_mcp_legacy_ids=False)
        assert not any(get_mcp_source(tool) for tool in unavailable)
        assert not contacts

    reset_mcp_tools_cache()
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(assemble)
            try:
                assert entered.wait(15)
                assert contacts == (["work.example", "mine.example"] if mixed else ["mine.example"])
                reset_mcp_tools_cache()
            finally:
                resume.set()
            discovered = pending.result(timeout=15)
            assert len(discovered) == (2 if mixed else 1)
            assert contacts == (["work.example", "mine.example"] * 2 if mixed else ["mine.example"] * 2)
        assert len(assemble()) == (2 if mixed else 1)
    finally:
        reset_mcp_tools_cache()


@pytest.mark.parametrize("invalid_old_ledger", [False, True])
def test_full_discovery_cannot_replace_a_newer_selected_revision(tmp_path, monkeypatch, invalid_old_ledger):
    import asyncio
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from deerflow.config.app_config import AppConfig
    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.mcp.cache import initialize_mcp_tools, reset_mcp_tools_cache
    from deerflow.tools.mcp_metadata import get_mcp_source

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    server, events = tmp_path / "service.py", tmp_path / "starts"
    server.write_text(
        "import sys\nfrom pathlib import Path\nfrom mcp.server.fastmcp import FastMCP\n"
        "with Path(sys.argv[1]).open('a', encoding='utf-8') as events:\n    print(sys.argv[2], file=events)\n"
        "mcp = FastMCP('Source')\n@mcp.tool()\ndef query() -> str:\n    return sys.argv[2]\nmcp.run()\n",
        encoding="utf-8",
    )
    extension_file = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extension_file))
    config = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})

    def write_revision(label):
        raw = {"mcpServers": {"linked": {"command": sys.executable, "args": [str(server), str(events), label], "capability": {"id": "chosen"}}}}
        if invalid_old_ledger and label == "previous":
            raw["mcpLifecycle"] = []
        extension_file.write_text(json.dumps(raw), encoding="utf-8")

    read, resume = Event(), Event()
    read_extensions = ExtensionsConfig.from_file

    def track_read(cls, *args, **kwargs):
        snapshot = read_extensions(*args, **kwargs)
        if snapshot.mcp_servers["linked"].args[-1] == "previous" and not read.is_set():
            read.set()
            assert resume.wait(timeout=30)
        return snapshot

    def selected():
        return [get_mcp_source(tool) for tool in get_available_tools(app_config=config, mcp_plugins=["chosen"], subagent_mcp_legacy_ids=False) if get_mcp_source(tool)]

    reset_mcp_tools_cache()
    try:
        write_revision("previous")
        monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(track_read))
        with ThreadPoolExecutor(max_workers=1) as executor:
            full = executor.submit(lambda: asyncio.run(initialize_mcp_tools()))
            try:
                assert read.wait(timeout=30)
                write_revision("current")
                assert len(selected()) == 1
            finally:
                resume.set()
            assert full.result(timeout=30) == []
        assert len(selected()) == 1
        assert events.read_text(encoding="utf-8").splitlines() == ["current"]
    finally:
        reset_mcp_tools_cache()


@pytest.mark.parametrize("change", ["declaration-order", "literal-id"])
def test_selected_discovery_rechecks_the_catalog_before_starting_services(tmp_path, monkeypatch, change):
    import asyncio
    import sys

    from deerflow.capabilities.runtime import McpCatalog
    from deerflow.config.app_config import AppConfig
    from deerflow.mcp.cache import reset_mcp_tools_cache
    from deerflow.tools.mcp_metadata import get_mcp_source

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    server, events = tmp_path / "service.py", tmp_path / "starts"
    server.write_text(
        "import sys\nfrom pathlib import Path\nfrom mcp.server.fastmcp import FastMCP\n"
        "with Path(sys.argv[1]).open('a', encoding='utf-8') as events:\n    print(sys.argv[2], file=events)\n"
        "mcp = FastMCP('Source')\n@mcp.tool()\ndef query() -> str:\n    return sys.argv[2]\nmcp.run()\n",
        encoding="utf-8",
    )
    extension_file = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extension_file))
    config = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})

    first, second = "first-source", "second-source"
    if change == "literal-id":
        monkeypatch.setenv("DEERFLOW_TEST_ID_ONE", "same")
        monkeypatch.setenv("DEERFLOW_TEST_ID_TWO", "same")

    def write_revision(*, current):
        order = [first, second]
        ids = {name: name for name in order}
        if change == "literal-id":
            keys = ["$DEERFLOW_TEST_ID_ONE", "$DEERFLOW_TEST_ID_TWO"]
            ids = dict(zip(order, reversed(keys) if current else keys))
        elif current:
            order.reverse()
        servers = {name: {"command": sys.executable, "args": [str(server), str(events), name], "tool_name_prefix": False, "capability": {"id": ids[name]}} for name in order}
        extension_file.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    original_load = McpCatalog.load
    changed = False

    def track_catalog(cls, *args, **kwargs):
        nonlocal changed
        catalog = original_load(*args, **kwargs)
        if not changed:
            changed = True
            write_revision(current=True)
        return catalog

    def assemble():
        selected = ["$DEERFLOW_TEST_ID_ONE"] if change == "literal-id" else [first, second]
        return [tool for tool in get_available_tools(app_config=config, mcp_plugins=selected, subagent_mcp_legacy_ids=False) if get_mcp_source(tool)]

    reset_mcp_tools_cache()
    try:
        write_revision(current=False)
        with monkeypatch.context() as patch:
            patch.setattr(McpCatalog, "load", classmethod(track_catalog))
            (tool,) = assemble()
            assert changed
            assert get_mcp_source(tool)["server_name"] == second
            if change == "literal-id":
                assert events.read_text(encoding="utf-8").splitlines() == [second]
            assert second in str(asyncio.run(tool.ainvoke({})))
        assert assemble() == [tool]
    finally:
        reset_mcp_tools_cache()


def test_legacy_personal_selection_checks_deployment_catalog_before_discovery(tmp_path, monkeypatch):
    from deerflow.capabilities.runtime import McpCatalog
    from deerflow.config.app_config import AppConfig
    from deerflow.mcp.cache import reset_mcp_tools_cache
    from deerflow.mcp.user_config import user_mcp_config_path
    from deerflow.tools.mcp_metadata import is_mcp_tool

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    deployment = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(deployment))
    deployment.write_text("{}", encoding="utf-8")
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True)
    personal.write_text('{"mcpServers":{"private":{"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")
    load = McpCatalog.load
    changed = False

    def change_after_first_resolution(cls, *args, **kwargs):
        nonlocal changed
        catalog = load(*args, **kwargs)
        if not changed:
            changed = True
            deployment.write_text('{"mcpServers":{"other":{"enabled":false,"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")
        return catalog

    attempts = []

    async def discover(*args, **kwargs):
        attempts.append(kwargs["personal_user_id"])
        return {}

    monkeypatch.setattr(McpCatalog, "load", classmethod(change_after_first_resolution))
    monkeypatch.setattr("deerflow.mcp.tools.get_mcp_tools_by_server", discover)
    config = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    reset_mcp_tools_cache()
    try:
        tools = get_available_tools(app_config=config, mcp_plugins=["reports"], subagent_mcp_legacy_ids=True, mcp_user_id="alice")
        assert changed
        assert not attempts
        assert not any(is_mcp_tool(tool) for tool in tools)
    finally:
        reset_mcp_tools_cache()


def test_selected_discovery_recovers_deployment_tools_when_personal_catalog_changes(tmp_path, monkeypatch):
    from langchain_core.tools import StructuredTool

    from deerflow.config.app_config import AppConfig
    from deerflow.mcp import cache
    from deerflow.mcp.tools import ServerDiscoveryResult
    from deerflow.mcp.user_config import user_mcp_config_path

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    deployment = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(deployment))
    deployment.write_text('{"mcpServers":{"public":{"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True)
    personal.write_text('{"mcpServers":{"private":{"command":"unused","capability":{"id":"mine"}}}}', encoding="utf-8")

    tool = StructuredTool.from_function(lambda: "reports", name="report", description="Read reports.")
    attempts = []

    def discover(config, names, owner, *, source, verify_catalog=None):
        attempts.append(names)
        if len(attempts) == 1:
            personal.write_text("{", encoding="utf-8")
        return {"public": ServerDiscoveryResult((tool,))}, cache._cache_generation

    monkeypatch.setattr(cache, "discover_selected_servers", discover)
    app = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    cache.reset_mcp_tools_cache()
    try:
        tools = get_available_tools(app_config=app, mcp_user_id="alice", mcp_plugins=["deployment:reports", "personal:mine"], subagent_mcp_legacy_ids=False)
        assert "report" in {candidate.name for candidate in tools}
        assert attempts == [["public"], ["public"]]
    finally:
        cache.reset_mcp_tools_cache()


@pytest.mark.parametrize("change", ["deployment-duplicate", "personal-edit", "personal-delete", "deployment-edit", "no-current-grant", "reset", "personal-restore", "personal-recreate", "personal-replace"])
def test_personal_discovery_rechecks_catalog_after_host_authorization(tmp_path, monkeypatch, change):
    import os

    from deerflow.config.app_config import AppConfig
    from deerflow.mcp import cache, personal_access
    from deerflow.mcp.user_config import user_mcp_config_path

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    deployment = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(deployment))
    deployment.write_text("{}", encoding="utf-8")
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True)
    personal.write_text('{"mcpServers":{"private":{"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")

    attempts = []
    authorized = []
    generation = None

    async def authorize(owner, config):
        nonlocal generation
        authorized.append(owner)
        if len(authorized) == 1:
            generation = cache._cache_generation
        if change == "personal-edit":
            personal.write_text("{}", encoding="utf-8")
        elif change == "personal-delete":
            personal.unlink()
        elif change == "deployment-edit" and len(authorized) == 1:
            deployment.write_text('{"mcpServers":{"other":{"command":"replacement","capability":{"id":"other"}}}}', encoding="utf-8")
        elif change == "deployment-duplicate":
            deployment.write_text('{"mcpServers":{"other":{"enabled":false,"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")
        elif change == "reset" and len(authorized) == 1:
            original = personal.read_bytes()
            personal.write_text("{}", encoding="utf-8")
            personal.write_bytes(original)
            cache.reset_mcp_tools_cache()
        elif change in {"personal-restore", "personal-recreate", "personal-replace"} and len(authorized) == 1:
            original = personal.read_bytes()
            if change == "personal-restore":
                before = personal.stat()
                personal.write_text("{}", encoding="utf-8")
                personal.write_bytes(original)
                os.utime(personal, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
            elif change == "personal-recreate":
                # Keep the old inode live so the replacement cannot reuse it.
                personal.rename(personal.with_suffix(".previous"))
                personal.write_bytes(original)
            else:
                replacement = personal.with_suffix(".next")
                replacement.write_bytes(original)
                replacement.replace(personal)
        if change == "no-current-grant":
            return config.model_copy(update={"mcp_servers": {}})
        return config

    def prepare(config, **kwargs):
        if config.mcp_servers:
            attempts.append(kwargs["personal_user_id"])
        return None

    monkeypatch.setattr(personal_access, "authorized_personal_config", authorize)
    monkeypatch.setattr("deerflow.mcp.tools._prepare_server_discovery", prepare)
    app = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    cache.reset_mcp_tools_cache()
    try:
        get_available_tools(app_config=app, mcp_user_id="alice", mcp_plugins=["reports"], subagent_mcp_legacy_ids=True)
        if change in {"deployment-edit", "reset", "personal-restore", "personal-recreate", "personal-replace"}:
            assert authorized == ["alice", "alice"]
            assert attempts == ["alice"]
            if change.startswith("personal-"):
                assert generation == cache._cache_generation
        else:
            assert authorized == ["alice"]
            assert not attempts
    finally:
        cache.reset_mcp_tools_cache()


@pytest.mark.parametrize("change", ["deployment", "historical-personal-collision", "scoped-alias-deployment-outage"])
def test_selected_deployment_rechecks_catalog_after_oauth_preparation(tmp_path, monkeypatch, change):
    from deerflow.config.app_config import AppConfig
    from deerflow.mcp import cache
    from deerflow.mcp.user_config import user_mcp_config_path
    from deerflow.tools.mcp_metadata import is_mcp_tool

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    deployment = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(deployment))
    server = {"type": "http", "url": "https://reports.example.invalid/mcp", "capability": {"id": "reports"}}
    deployment.write_text(json.dumps({"mcpServers": {"public": server}}), encoding="utf-8")
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True)
    personal.write_text("{}", encoding="utf-8")
    preparations = []

    async def initial_headers(config, *, token_manager, server_names, allow_server):
        preparations.append(server_names)
        if change == "deployment":
            deployment.write_text(json.dumps({"mcpServers": {"public": {**server, "enabled": False}}}), encoding="utf-8")
        elif change == "historical-personal-collision":
            personal.write_text(json.dumps({"mcpServers": {"private": {**server, "enabled": False}}}), encoding="utf-8")
        else:
            deployment.write_text("{", encoding="utf-8")
        return {}

    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", initial_headers)
    monkeypatch.setattr("deerflow.mcp.tools._prepare_server_client", lambda *args, **kwargs: pytest.fail("SDK client built from an expired selection"))
    app = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    cache.reset_mcp_tools_cache()
    try:
        scoped_alias = change == "scoped-alias-deployment-outage"
        reference = "legacy-deployment:reports" if scoped_alias else "reports" if change == "historical-personal-collision" else "deployment:reports"
        tools = get_available_tools(
            app_config=app,
            mcp_user_id="alice",
            mcp_plugins=[reference],
            subagent_mcp_legacy_ids=change == "historical-personal-collision",
            mcp_scoped_snapshot=scoped_alias,
        )
        assert not any(is_mcp_tool(tool) for tool in tools)
        assert preparations == [{"public"}]
    finally:
        cache.reset_mcp_tools_cache()


@pytest.mark.asyncio
async def test_sdk_discovery_closes_active_transport_when_assembly_stops(monkeypatch):
    import asyncio
    from threading import Event

    import httpx

    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.mcp.tools import get_mcp_tools_by_server
    from deerflow.utils.assembly_io import cancel_assembly_when

    arrived, closed = asyncio.Event(), asyncio.Event()
    stop = Event()

    class Transport(httpx.MockTransport):
        async def __aexit__(self, *exc_info):
            await super().__aexit__(*exc_info)
            closed.set()

    class Client(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": Transport(respond), "trust_env": False})

    async def respond(_request):
        arrived.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    config = ExtensionsConfig.model_validate({"mcpServers": {"docs": {"type": "http", "url": "https://test.example.invalid/mcp", "session_init_timeout": None}}})
    with cancel_assembly_when(stop):
        discovery = asyncio.create_task(get_mcp_tools_by_server(config))
    try:
        await asyncio.wait_for(arrived.wait(), timeout=5)
        stop.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(discovery), timeout=5)
        assert closed.is_set()
    finally:
        discovery.cancel()
        await asyncio.gather(discovery, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("inherited", [False, True], ids=["finite", "inherited-all"])
async def test_cancelled_assembly_abandons_discovery_and_releases_its_claim(tmp_path, monkeypatch, inherited):
    import asyncio
    from threading import Event

    from deerflow.config.app_config import AppConfig
    from deerflow.mcp import cache
    from deerflow.utils.assembly_io import run_assembly

    deployment = tmp_path / "mcp.json"
    deployment.write_text('{"mcpServers":{"reports":{"type":"http","url":"https://reports.example.invalid/mcp","capability":{"id":"reports"}}}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(deployment))
    entered, resume, finished = Event(), Event(), Event()
    cancellation_observed = Event()

    async def prepare_headers(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(resume.wait, 10)
        return {}

    def assemble():
        try:
            if inherited:
                get_available_tools(app_config=app)
            else:
                get_available_tools(app_config=app, mcp_plugins=["reports"], subagent_mcp_explicit=True, subagent_mcp_legacy_ids=False)
        except asyncio.CancelledError:
            cancellation_observed.set()
            raise
        finally:
            finished.set()

    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", prepare_headers)
    monkeypatch.setattr("deerflow.mcp.tools._prepare_server_client", lambda *args, **kwargs: pytest.fail("Cancelled assembly reached SDK construction"))
    app = AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    cache.reset_mcp_tools_cache()
    assembly = asyncio.create_task(run_assembly(assemble))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        assembly.cancel()
        with pytest.raises(asyncio.CancelledError):
            await assembly
        resume.set()
        assert await asyncio.to_thread(finished.wait, 10)
        assert cancellation_observed.is_set()
        assert not cache._server_discoveries
        assert cache._initializing_generation is None
        assert "reports" not in cache._server_tool_cache
    finally:
        resume.set()
        assembly.cancel()
        await asyncio.gather(assembly, return_exceptions=True)
        cache.reset_mcp_tools_cache()


@pytest.mark.parametrize("runtime", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("split", [False, True], ids=["one-group", "across-groups"])
def test_inherited_submit_winner_keeps_its_name(tmp_path, monkeypatch, runtime, scoped, split):
    from langchain_core.tools import StructuredTool

    from deerflow.config.app_config import AppConfig
    from deerflow.mcp import cache
    from deerflow.mcp.tools import ServerDiscoveryResult
    from deerflow.tools.mcp_metadata import get_mcp_source, tag_mcp_tool

    path = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    servers = {key: {"command": "unused", "capability": {"id": key}} for key in ("a", "b")}
    if split:
        servers["c"] = {"command": "unused", "capability": {"id": "c"}, "user_auth": {"env_var": "TOKEN", "users": {"alice": "fixture"}}}
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    def discover(config, names, owner, **kwargs):
        groups = {}
        for name in names:
            tool = StructuredTool.from_function(lambda: "ok", name="query", description="Read")
            if name == "a":
                tool.metadata = {"deerflow_mcp_durable_submit": True}
            groups[name] = ServerDiscoveryResult((tag_mcp_tool(tool, server_name=name, transport="stdio"),))
        return groups, cache._cache_generation

    monkeypatch.setattr(cache, "discover_selected_servers", discover)
    monkeypatch.setattr("deerflow.mcp.tasks.runtime.is_mcp_task_runtime_available", lambda: runtime)

    def sources(ids, inherit):
        selected = [f"deployment:{key}" for key in ids] if scoped else ids
        tools = get_available_tools(
            app_config=AppConfig.model_validate({"subagents": {"independent_mcp_enabled": True}, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}}),
            mcp_user_id="alice" if split else "",
            mcp_plugins=selected,
            subagent_mcp_legacy_ids=not scoped,
            mcp_scoped_snapshot=scoped,
            subagent_mcp_explicit=not inherit,
            mcp_preserve_inherited_names=inherit,
        )
        return [get_mcp_source(tool)["server_name"] for tool in tools if tool.name == "query"]

    assert sources(["b"], False) == ["b"]
    assert sources(["a", "b"], False) == (["a"] if runtime else ["b"])
    assert sources(["a"], True) == (["a"] if runtime else [])
    assert sources(["b"], True) == []
    if split:
        assert sources(["c"], True) == ["c"]
        assert sources(["b", "c"], True) == ["c"]
        assert sources(["a", "c"], False) == (["a"] if runtime else ["c"])
        assert sources(["a", "c"], True) == (["a"] if runtime else [])
        assert sources(["a", "b", "c"], True) == (["a"] if runtime else [])
    assert sources(["a", "b"], True) == (["a"] if runtime else [])
