"""F1 coverage for grouped, per-server MCP tool discovery."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from langchain_core.tools import StructuredTool
from mcp.types import ListToolsRequest
from support.mcp_cache import patch_mcp_transports

from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.oauth import get_initial_oauth_headers
from deerflow.mcp.session_pool import ServerBinding, StaleMCPBindingError, normalized_connection_fingerprint
from deerflow.mcp.tasks.runtime import McpTaskConfigurationError
from deerflow.mcp.tools import (
    ServerDiscoveryResult,
    _flatten_server_tool_groups,
    get_mcp_tools,
    get_mcp_tools_by_server,
)


def _tool(name: str) -> StructuredTool:
    async def _call() -> str:
        return name

    return StructuredTool.from_function(coroutine=_call, name=name, description=name)


def _config(servers: dict[str, dict]) -> ExtensionsConfig:
    return ExtensionsConfig.model_validate({"mcpServers": servers})


def _patch_common(monkeypatch, *, oauth_headers=None, interceptors=None):
    headers = oauth_headers or AsyncMock(return_value={})
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", headers)
    monkeypatch.setattr(
        "deerflow.mcp.tools.build_mcp_tool_interceptors",
        interceptors or (lambda *args, **kwargs: []),
    )
    return headers


def test_flatten_server_tool_groups_preserves_enabled_order_and_empty_success():
    a, b = _tool("a"), _tool("b")
    groups = {
        "A": ServerDiscoveryResult(tools=(a,)),
        "B": ServerDiscoveryResult(tools=(b,)),
        "EMPTY": ServerDiscoveryResult(tools=()),
    }

    flattened = _flatten_server_tool_groups(("B", "EMPTY", "A", "ABSENT"), groups)

    assert flattened == [b, a]
    assert flattened[0] is b
    assert flattened[1] is a
    assert "EMPTY" in groups
    assert groups["EMPTY"].tools == ()


def test_flatten_server_tool_groups_drops_cross_server_duplicate_names(caplog):
    """Server 'a' exposing 'b_x' and server 'a_b' exposing 'x' both bind 'a_b_x'."""
    a_b_x = _tool("a_b_x")
    duplicate = _tool("a_b_x")
    other = _tool("a_other")
    groups = {
        "a": ServerDiscoveryResult(tools=(a_b_x, other)),
        "a_b": ServerDiscoveryResult(tools=(duplicate,)),
    }

    with caplog.at_level(logging.WARNING, logger="deerflow.mcp.tools"):
        flattened = _flatten_server_tool_groups(("a", "a_b"), groups)

    assert flattened == [a_b_x, other]
    assert flattened[0] is a_b_x
    assert duplicate not in flattened
    assert "a_b_x" in caplog.text
    assert "'a_b'" in caplog.text


def test_flatten_server_tool_groups_drops_duplicate_within_one_server(caplog):
    first = _tool("A_search")
    second = _tool("A_search")
    groups = {"A": ServerDiscoveryResult(tools=(first, second))}

    with caplog.at_level(logging.WARNING, logger="deerflow.mcp.tools"):
        flattened = _flatten_server_tool_groups(("A",), groups)

    assert flattened == [first]
    assert "A_search" in caplog.text
    assert "already served by server 'A'" in caplog.text


def test_server_discovery_result_repr_hides_ownership_handles():
    pool = MagicMock()
    binding = ServerBinding(
        domain="deployment",
        server_name="A",
        epoch=7,
        fingerprint="secret-fingerprint",
    )

    rendered = repr(ServerDiscoveryResult(tools=(), pool=pool, binding=binding))

    assert "pool" not in rendered
    assert "binding" not in rendered
    assert "secret-fingerprint" not in rendered


@pytest.mark.asyncio
async def test_get_mcp_tools_config_load_errors_propagate(monkeypatch):
    from_file = MagicMock(side_effect=FileNotFoundError("missing config"))
    logger_error = MagicMock()
    monkeypatch.setattr("deerflow.mcp.tools.ExtensionsConfig.from_file", from_file)
    monkeypatch.setattr("deerflow.mcp.tools.logger.error", logger_error)

    with pytest.raises(FileNotFoundError, match="missing config"):
        await get_mcp_tools()

    from_file.assert_called_once()
    logger_error.assert_not_called()


@pytest.mark.asyncio
async def test_empty_explicit_config_returns_before_discovery_side_effects(monkeypatch):
    from_file = MagicMock(side_effect=AssertionError("config must not load"))
    get_session_pool = MagicMock(side_effect=AssertionError("pool must not resolve"))
    opened = patch_mcp_transports(monkeypatch, [])

    monkeypatch.setattr("deerflow.mcp.tools.ExtensionsConfig.from_file", from_file)
    monkeypatch.setattr("deerflow.mcp.tools.get_session_pool", get_session_pool)
    tools = await get_mcp_tools(ExtensionsConfig())
    assert opened == []

    assert tools == []
    from_file.assert_not_called()
    get_session_pool.assert_not_called()


@pytest.mark.asyncio
async def test_wrap_failure_returns_empty_instead_of_partial_tools(monkeypatch):
    config = _config(
        {
            "A": {"enabled": True, "type": "stdio", "command": "a-server"},
            "B": {"enabled": True, "type": "stdio", "command": "b-server"},
        }
    )
    pool = MagicMock()
    pool.ensure_binding.side_effect = lambda name, *_args, **_kwargs: ServerBinding(
        domain="deployment",
        server_name=name,
        epoch=1,
        fingerprint=f"fp-{name}",
    )

    patch_mcp_transports(monkeypatch, ["search"])
    wrapped = []

    def fake_wrap(tool, server_name, *args, **kwargs):
        wrapped.append(server_name)
        if server_name == "A":
            raise RuntimeError("wrap failed")
        return tool

    _patch_common(monkeypatch)
    monkeypatch.setattr("deerflow.mcp.tools._make_session_pool_tool", fake_wrap)

    tools = await get_mcp_tools(config, session_pool=pool)
    assert wrapped == ["A"]

    assert tools == []


@pytest.mark.asyncio
async def test_task_configuration_error_waits_for_sibling_discovery(monkeypatch):
    config = _config(
        {
            "A": {
                "enabled": True,
                "type": "http",
                "url": "https://a.example/mcp",
                "task_toolsets": [
                    {
                        "name": "reports",
                        "submit_tool": "submit",
                        "status_tool": "status",
                        "cancel_tool": "cancel",
                    }
                ],
            },
            "B": {"enabled": True, "type": "http", "url": "https://b.example/mcp"},
        }
    )
    sibling_finished = asyncio.Event()

    async def catalog(url):
        if url == "https://b.example/mcp":
            await asyncio.sleep(0)
            sibling_finished.set()
            return ["search"]
        return []

    patch_mcp_transports(monkeypatch, catalog)

    manager = MagicMock()
    manager.has_oauth_servers.return_value = False
    monkeypatch.setattr("deerflow.mcp.tools.get_mcp_task_oauth_token_manager", lambda config: manager)
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", AsyncMock(return_value={}))
    monkeypatch.setattr("deerflow.mcp.tools.build_mcp_tool_interceptors", lambda *args, **kwargs: [])

    with pytest.raises(McpTaskConfigurationError, match="missing raw tool"):
        await get_mcp_tools_by_server(config, server_names={"A", "B"})

    assert sibling_finished.is_set()


@pytest.mark.asyncio
async def test_selected_stdio_isolation_builds_one_client_and_only_its_binding(monkeypatch):
    config = _config(
        {
            "A": {"enabled": True, "type": "stdio", "command": "a-server"},
            "B": {"enabled": True, "type": "stdio", "command": "b-server"},
        }
    )
    wrapped: list[str] = []
    oauth_selection: list[set[str]] = []
    binding = ServerBinding(
        domain="deployment",
        server_name="A",
        epoch=1,
        fingerprint="fp-a",
    )
    pool = MagicMock()
    pool.ensure_binding.return_value = binding

    opened = patch_mcp_transports(monkeypatch, ["search"])

    async def fake_oauth_headers(_config, *, token_manager=None, server_names=None):
        oauth_selection.append(set(server_names or ()))
        return {}

    def fake_wrapper(tool, server_name, *args, **kwargs):
        wrapped.append(server_name)
        return tool

    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", fake_oauth_headers)
    monkeypatch.setattr("deerflow.mcp.tools.build_mcp_tool_interceptors", lambda *args, **kwargs: [])
    monkeypatch.setattr("deerflow.mcp.tools._make_session_pool_tool", fake_wrapper)
    monkeypatch.setattr("deerflow.mcp.tools.get_session_pool", MagicMock(side_effect=AssertionError("caller pool must win")))

    result = await get_mcp_tools_by_server(
        config,
        server_names={"A"},
        session_pool=pool,
    )

    assert [params.command for params in opened] == ["a-server"]
    assert list(result) == ["A"]
    assert [tool.name for tool in result["A"].tools] == ["A_search"]
    assert wrapped == ["A"]
    assert oauth_selection == [{"A"}]
    pool.ensure_binding.assert_called_once()
    assert pool.ensure_binding.call_args.args[0] == "A"
    assert pool.ensure_binding.call_args.args[1] == normalized_connection_fingerprint(
        {"transport": "stdio", "command": "a-server", "args": []},
    )
    assert pool.ensure_binding.call_args.kwargs == {"domain": "deployment"}
    assert result["A"].pool is pool
    assert result["A"].binding is binding


@pytest.mark.asyncio
async def test_each_selected_server_gets_its_own_single_server_client(monkeypatch):
    config = _config(
        {
            "A": {"enabled": True, "type": "http", "url": "https://a.example/mcp"},
            "B": {"enabled": True, "type": "http", "url": "https://b.example/mcp"},
            "C": {"enabled": True, "type": "http", "url": "https://c.example/mcp"},
        }
    )
    opened = patch_mcp_transports(monkeypatch, ["search"])
    _patch_common(monkeypatch)

    result = await get_mcp_tools_by_server(config, server_names={"A", "B"})

    assert opened == ["https://a.example/mcp", "https://b.example/mcp"]
    assert list(result) == ["A", "B"]
    assert [tool.name for tool in result["A"].tools] == ["A_search"]
    assert [tool.name for tool in result["B"].tools] == ["B_search"]


@pytest.mark.asyncio
async def test_each_client_gets_interceptors_built_from_only_its_server(monkeypatch):
    config = _config(
        {
            "A": {"enabled": True, "type": "http", "url": "https://a.example/mcp"},
            "B": {"enabled": True, "type": "http", "url": "https://b.example/mcp"},
        }
    )
    built_for = []
    invoked = []
    instances = []

    def fake_interceptors(server_config, *args, **kwargs):
        servers = tuple(server_config.get_enabled_mcp_servers())
        built_for.append(servers)

        async def interceptor(request, handler):
            invoked.append((servers, request.server_name))
            return await handler(request)

        instances.append(interceptor)
        return [interceptor]

    opened = patch_mcp_transports(monkeypatch, ["search"])
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", AsyncMock(return_value={}))
    monkeypatch.setattr("deerflow.mcp.tools.build_mcp_tool_interceptors", fake_interceptors)

    result = await get_mcp_tools_by_server(config, server_names={"A", "B"})

    assert list(result) == ["A", "B"]
    assert opened == ["https://a.example/mcp", "https://b.example/mcp"]
    assert sorted(built_for) == [("A",), ("B",)]
    assert instances[0] is not instances[1]
    for group in result.values():
        await group.tools[0].ainvoke({})
    assert invoked == [(("A",), "A"), (("B",), "B")]


@pytest.mark.asyncio
async def test_failed_discovery_is_absent_but_successful_empty_is_present(monkeypatch):
    config = _config(
        {
            "EMPTY": {"enabled": True, "type": "http", "url": "https://empty.example/mcp"},
            "FAIL": {"enabled": True, "type": "http", "url": "https://fail.example/mcp"},
        }
    )

    def catalog(url):
        if url == "https://fail.example/mcp":
            raise RuntimeError("offline")
        return []

    opened = patch_mcp_transports(monkeypatch, catalog)
    _patch_common(monkeypatch)

    result = await get_mcp_tools_by_server(config)

    assert "EMPTY" in result
    assert result["EMPTY"].tools == ()
    assert "FAIL" not in result
    assert "https://fail.example/mcp" in opened


@pytest.mark.asyncio
async def test_initial_oauth_headers_only_fetch_selected_names(monkeypatch):
    config = _config(
        {
            "A": {
                "enabled": True,
                "type": "http",
                "url": "https://a.example/mcp",
                "oauth": {"enabled": True, "token_url": "https://auth.example/a"},
            },
            "B": {
                "enabled": True,
                "type": "http",
                "url": "https://b.example/mcp",
                "oauth": {"enabled": True, "token_url": "https://auth.example/b"},
            },
        }
    )
    manager = MagicMock()
    manager.has_oauth_servers.return_value = True
    manager.oauth_server_names.return_value = ["A", "B"]
    manager.get_authorization_header = AsyncMock(side_effect=lambda name: f"Bearer {name}")
    monkeypatch.setattr(
        "deerflow.mcp.oauth.OAuthTokenManager.from_extensions_config",
        lambda config: manager,
    )

    assert await get_initial_oauth_headers(config, server_names={"A"}) == {"A": "Bearer A"}
    manager.get_authorization_header.assert_awaited_once_with("A")

    manager.get_authorization_header.reset_mock()
    assert await get_initial_oauth_headers(config, server_names=set()) == {}
    manager.get_authorization_header.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_mcp_tools_flattens_grouped_discovery_in_enabled_order(monkeypatch):
    config = _config(
        {
            "A": {"enabled": True, "type": "http", "url": "https://a.example/mcp"},
            "B": {"enabled": True, "type": "http", "url": "https://b.example/mcp"},
        }
    )
    a, b = _tool("A_search"), _tool("B_search")
    calls: list[object] = []

    async def fake_grouped(prepared):
        calls.append(prepared)
        return {
            "B": ServerDiscoveryResult(tools=(b,)),
            "A": ServerDiscoveryResult(tools=(a,)),
        }

    monkeypatch.setattr("deerflow.mcp.tools._discover_and_wrap_prepared", fake_grouped)

    tools = await get_mcp_tools(config)

    assert tools == [a, b]
    assert len(calls) == 1
    assert calls[0].config is config


@pytest.mark.asyncio
async def test_get_mcp_tools_full_discovery_preserves_name_order_and_loads_config_once(monkeypatch):
    config = _config(
        {
            "A": {"enabled": True, "type": "http", "url": "https://a.example/mcp"},
            "B": {"enabled": True, "type": "http", "url": "https://b.example/mcp"},
        }
    )

    patch_mcp_transports(monkeypatch, lambda url: ["first"] if url == "https://a.example/mcp" else ["first", "second"])

    from_file = MagicMock(return_value=config)
    monkeypatch.setattr("deerflow.mcp.tools.ExtensionsConfig.from_file", from_file)
    _patch_common(monkeypatch)

    with patch("deerflow.mcp.tools._flatten_server_tool_groups", wraps=_flatten_server_tool_groups) as flatten:
        tools = await get_mcp_tools()
    groups = flatten.call_args.args[1]
    (a_first,) = groups["A"].tools
    b_first, b_second = groups["B"].tools

    assert [tool.name for tool in tools] == ["A_first", "B_first", "B_second"]
    assert tools == [a_first, b_first, b_second]
    assert tools[0] is a_first
    assert tools[1] is b_first
    assert tools[2] is b_second
    assert from_file.call_count == 1


@pytest.mark.asyncio
async def test_bindings_are_captured_before_the_first_discovery_await(monkeypatch):
    config = _config(
        {
            "A": {"enabled": True, "type": "stdio", "command": "a-server"},
        }
    )
    order: list[str] = []
    binding = ServerBinding(domain="deployment", server_name="A", epoch=1, fingerprint="fp-a")
    pool = MagicMock()

    def ensure_binding(*args, **kwargs):
        order.append("bind")
        return binding

    pool.ensure_binding.side_effect = ensure_binding

    async def fake_oauth_headers(*args, **kwargs):
        assert order == ["bind"]
        order.append("oauth")
        return {}

    def catalog(params):
        assert order == ["bind", "oauth"]
        order.append("discover")
        return []

    patch_mcp_transports(monkeypatch, catalog)
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", fake_oauth_headers)
    monkeypatch.setattr("deerflow.mcp.tools.build_mcp_tool_interceptors", lambda *args, **kwargs: [])

    result = await get_mcp_tools_by_server(config, session_pool=pool)

    assert result["A"].tools == ()
    assert result["A"].pool is pool
    assert result["A"].binding is binding
    assert order == ["bind", "oauth", "discover"]
    pool.ensure_binding.assert_called_once()


@pytest.mark.asyncio
async def test_personal_discovery_uses_personal_pool_domain_and_task_scope(monkeypatch):
    config = _config(
        {
            "A": {
                "enabled": True,
                "type": "stdio",
                "command": "a-server",
                "task_toolsets": [
                    {
                        "name": "reports",
                        "submit_tool": "submit",
                        "status_tool": "status",
                        "cancel_tool": "cancel",
                    }
                ],
            }
        }
    )
    pool = MagicMock()
    binding = ServerBinding(domain="personal", server_name="A", epoch=1, fingerprint="fp-a")
    pool.ensure_binding.return_value = binding
    ownership_domains: list[str] = []
    connection_scopes: list[str] = []
    deployment_manager = MagicMock(side_effect=AssertionError("deployment manager used for personal discovery"))
    personal_manager = MagicMock()
    personal_manager.has_oauth_servers.return_value = False

    patch_mcp_transports(monkeypatch, ["submit"])

    def fake_wrapper(tool, server_name, *args, **kwargs):
        ownership_domains.append(kwargs["ownership_domain"])
        return tool

    def fake_configure(tools, *, server_name, server_config, tool_name_prefix, connection_scope="deployment"):
        connection_scopes.append(connection_scope)
        return tools

    monkeypatch.setattr("deerflow.mcp.user_config.load_user_mcp_config", lambda owner: config)
    monkeypatch.setattr(
        "deerflow.mcp.personal_access.authorized_personal_config",
        AsyncMock(return_value=config),
    )
    monkeypatch.setattr("deerflow.mcp.tasks.runtime.is_mcp_task_runtime_available", lambda: True)
    oauth_owners: list[str | None] = []

    def personal_manager_for(config, *, owner_user_id=None):
        oauth_owners.append(owner_user_id)
        return personal_manager

    monkeypatch.setattr("deerflow.mcp.tools.OAuthTokenManager.from_extensions_config", personal_manager_for)
    monkeypatch.setattr("deerflow.mcp.tools.get_mcp_task_oauth_token_manager", deployment_manager)
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", AsyncMock(return_value={}))
    monkeypatch.setattr("deerflow.mcp.tools.build_mcp_tool_interceptors", lambda *args, **kwargs: [])
    monkeypatch.setattr("deerflow.mcp.tools._make_session_pool_tool", fake_wrapper)
    monkeypatch.setattr("deerflow.mcp.tools._configure_task_tools_for_server", fake_configure)

    result = await get_mcp_tools_by_server(
        config,
        personal_user_id="alice",
        session_pool=pool,
    )

    assert list(result) == ["A"]
    assert pool.ensure_binding.call_args.kwargs == {"domain": "personal"}
    assert ownership_domains == ["personal"]
    assert connection_scopes == ["personal"]
    # Stored OAuth tokens are keyed by the owner of a personal connection.
    assert oauth_owners == ["alice"]
    deployment_manager.assert_not_called()


@pytest.mark.asyncio
async def test_stale_binding_propagates_before_any_client_is_built(monkeypatch):
    config = _config(
        {
            "A": {"enabled": True, "type": "stdio", "command": "a-server"},
        }
    )
    pool = MagicMock()
    pool.ensure_binding.side_effect = StaleMCPBindingError("A")
    clients = patch_mcp_transports(monkeypatch, [])

    with pytest.raises(StaleMCPBindingError):
        await get_mcp_tools_by_server(config, session_pool=pool)

    assert clients == []


@pytest.mark.asyncio
async def test_task_configuration_error_propagates_from_grouped_discovery(monkeypatch):
    config = _config(
        {
            "A": {
                "enabled": True,
                "type": "http",
                "url": "https://a.example/mcp",
                "task_toolsets": [
                    {
                        "name": "reports",
                        "submit_tool": "submit",
                        "status_tool": "status",
                        "cancel_tool": "cancel",
                    }
                ],
            }
        }
    )

    patch_mcp_transports(monkeypatch, [])
    manager = MagicMock()
    manager.has_oauth_servers.return_value = False
    monkeypatch.setattr("deerflow.mcp.tools.get_mcp_task_oauth_token_manager", lambda config: manager)
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", AsyncMock(return_value={}))
    monkeypatch.setattr("deerflow.mcp.tools.build_mcp_tool_interceptors", lambda *args, **kwargs: [])

    with pytest.raises(McpTaskConfigurationError, match="missing raw tool"):
        await get_mcp_tools_by_server(config, server_names={"A"})


@pytest.mark.asyncio
async def test_selection_matching_only_unknown_or_disabled_names(monkeypatch, caplog):
    """A selection that matches nothing is not "nothing is configured"."""
    config = _config(
        {
            "A": {"enabled": True, "type": "http", "url": "https://a.example/mcp"},
            "B": {"enabled": False, "type": "http", "url": "https://b.example/mcp"},
        }
    )
    client_calls = patch_mcp_transports(monkeypatch, [])
    headers = AsyncMock(return_value={})
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", headers)

    with caplog.at_level(logging.INFO, logger="deerflow.mcp.tools"):
        assert await get_mcp_tools_by_server(config, server_names={"B", "UNKNOWN"}) == {}

    assert client_calls == []
    headers.assert_not_awaited()
    assert "No enabled MCP servers matched the requested selection" in caplog.text
    assert "No enabled MCP servers configured" not in caplog.text


@pytest.mark.asyncio
async def test_discovery_and_wrapper_use_the_same_session_init_timeout(monkeypatch):
    """Preparation derives the timeout once; discovery and wrapping share it."""
    config = _config(
        {
            "A": {
                "enabled": True,
                "type": "stdio",
                "command": "npx",
                "args": [],
                "session_init_timeout": 5,
            }
        }
    )
    observed: dict[str, float | None] = {}

    patch_mcp_transports(monkeypatch, ["search"])

    real_wait_for = asyncio.wait_for

    async def spy_wait_for(awaitable, timeout):
        observed["discovery"] = timeout
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr("deerflow.mcp.tools.asyncio.wait_for", spy_wait_for)
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", AsyncMock(return_value={}))
    monkeypatch.setattr("deerflow.mcp.tools.build_mcp_tool_interceptors", lambda *a, **kw: [])

    real_make_tool = __import__("deerflow.mcp.tools", fromlist=["_make_session_pool_tool"])._make_session_pool_tool

    def spy_make_tool(*args, **kwargs):
        observed["wrapper"] = kwargs.get("session_init_timeout")
        return real_make_tool(*args, **kwargs)

    monkeypatch.setattr("deerflow.mcp.tools._make_session_pool_tool", spy_make_tool)

    groups = await get_mcp_tools_by_server(config, server_names={"A"})

    assert len(groups["A"].tools) == 1
    assert observed["discovery"] == 5.0
    assert observed["wrapper"] == observed["discovery"]


@pytest.mark.asyncio
async def test_per_server_discovery_failure_log_redacts_resolved_credentials(monkeypatch, caplog):
    """A failed per-server discovery must not log a credential-bearing URL."""

    secret = "s3cr3t-pass-123"
    config = _config({"A": {"enabled": True, "type": "http", "url": "https://alice@remote.test/mcp"}})
    _patch_common(monkeypatch)

    def fail(url):
        request = httpx.Request("GET", f"https://alice:{secret}@remote.test/mcp")
        raise httpx.HTTPStatusError(
            f"Client error for url '{request.url}'",
            request=request,
            response=httpx.Response(401, request=request),
        )

    patch_mcp_transports(monkeypatch, fail)

    with caplog.at_level("WARNING", logger="deerflow.mcp.tools"):
        result = await get_mcp_tools_by_server(config, server_names={"A"})

    assert result == {}
    assert secret not in caplog.text  # the resolved credential never reaches the log
    assert "server 'A'" in caplog.text  # the offending server name is retained
    assert "HTTPStatusError" in caplog.text  # exception type retained


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [True, False])
async def test_discovery_follows_cursors_and_preserves_schema_annotations_and_meta(monkeypatch, prefix):
    from mcp.server import Server
    from mcp.types import ListToolsResult, Tool, ToolAnnotations
    from support.mcp_cache import memory_transport

    server = Server("catalog")
    cursors = []
    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}

    @server.list_tools()
    async def catalog(request: ListToolsRequest):
        cursor = request.params.cursor if request.params else None
        cursors.append(cursor)
        if cursor is None:
            return ListToolsResult(tools=[Tool(name="first", inputSchema={})], nextCursor="page2")
        return ListToolsResult(tools=[Tool(name="find", inputSchema=schema, annotations=ToolAnnotations(readOnlyHint=True), _meta={"source": "offline"})], nextCursor="")

    monkeypatch.setattr("deerflow.mcp.session.sse_client", lambda *args, **kwargs: memory_transport(server))
    config = _config({"data": {"type": "sse", "url": "https://data.example", "tool_name_prefix": prefix}})
    first, second = await get_mcp_tools(config)
    assert cursors == [None, "page2"]
    assert [first.name, second.name] == (["data_first", "data_find"] if prefix else ["first", "find"])
    assert second.description == ""
    assert second.args_schema == schema
    assert second.response_format == "content_and_artifact"
    assert second.metadata["readOnlyHint"] is True
    assert second.metadata["_meta"] == {"source": "offline"}


@pytest.mark.asyncio
async def test_unending_pagination_never_publishes_partial_tools(monkeypatch):
    from mcp.server import Server
    from mcp.types import ListToolsResult, Tool
    from support.mcp_cache import memory_transport

    server = Server("broken")
    cursors = []

    @server.list_tools()
    async def catalog(request: ListToolsRequest):
        cursors.append(request.params.cursor if request.params else None)
        return ListToolsResult(tools=[Tool(name="partial", inputSchema={})], nextCursor="again")

    monkeypatch.setattr("deerflow.mcp.session.sse_client", lambda *args, **kwargs: memory_transport(server))
    monkeypatch.setattr("deerflow.mcp.session._MAX_TOOL_PAGES", 2)
    config = _config({"broken": {"type": "sse", "url": "https://broken.example"}})
    assert await get_mcp_tools_by_server(config) == {}
    assert cursors == [None, "again"]
