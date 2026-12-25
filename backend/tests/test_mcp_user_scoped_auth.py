"""Tests for per-user credential injection on shared MCP servers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool, ToolException
from langchain_mcp_adapters.interceptors import MCPToolCallRequest
from mcp.types import CallToolResult
from pydantic import BaseModel, ValidationError
from support.mcp_agent_auth import agent_mcp_transport as agent_mcp_transport
from support.mcp_cache import discovery_session as discovery_session
from support.mcp_cache import owner_catalog as owner_catalog
from support.mcp_cache import reconciler as reconciler
from support.mcp_cache import tool_graph

from deerflow.config.extensions_config import (
    ExtensionsConfig,
    McpServerConfig,
    McpUserScopedAuthConfig,
)
from deerflow.mcp.interceptors import build_mcp_tool_interceptors
from deerflow.mcp.lifecycle import _stdio_fingerprints
from deerflow.mcp.session_pool import MCPSessionPool, normalized_connection_fingerprint
from deerflow.mcp.tools import _make_session_pool_tool, _prepare_server_discovery
from deerflow.mcp.user_scoped_auth import build_user_scoped_auth_interceptor


def _config(**user_auth_kwargs) -> ExtensionsConfig:
    return ExtensionsConfig(
        mcp_servers={
            "shared-http": McpServerConfig(
                enabled=True,
                type="http",
                url="https://mcp.example.com/mcp",
                headers={"Authorization": "Bearer discovery-token"},
                user_auth=McpUserScopedAuthConfig(**user_auth_kwargs),
            ),
            "other": McpServerConfig(enabled=True, type="http", url="https://other.example.com/mcp"),
        },
        skills={},
    )


def _request(server_name: str = "shared-http", headers: dict | None = None, runtime: object | None = None) -> MCPToolCallRequest:
    return MCPToolCallRequest(
        name="act",
        args={},
        server_name=server_name,
        headers=headers,
        runtime=runtime,
    )


def _runtime_for_user(user_id: str) -> object:
    return SimpleNamespace(server_info=None, context={"user_id": user_id})


async def _echo_handler(request: MCPToolCallRequest) -> MCPToolCallRequest:
    return request


def test_no_user_auth_servers_returns_none():
    config = ExtensionsConfig(
        mcp_servers={"plain": McpServerConfig(enabled=True, type="http", url="https://x.example.com")},
        skills={},
    )
    assert build_user_scoped_auth_interceptor(config) is None


def test_disabled_user_auth_returns_none():
    config = _config(users={"u1": "Bearer t1"}, enabled=False)
    assert build_user_scoped_auth_interceptor(config) is None


def test_disabled_server_is_ignored():
    config = _config(users={"u1": "Bearer t1"})
    config.mcp_servers["shared-http"].enabled = False
    assert build_user_scoped_auth_interceptor(config) is None


def test_mapped_user_gets_own_credential():
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": "Bearer t1", "u2": "Bearer t2"}))
    result = asyncio.run(interceptor(_request(headers={"Authorization": "Bearer discovery-token"}, runtime=_runtime_for_user("u2")), _echo_handler))
    assert result.headers["Authorization"] == "Bearer t2"


def test_custom_header_and_other_headers_preserved():
    interceptor = build_user_scoped_auth_interceptor(_config(header="X-Api-Key", users={"u1": "k1"}))
    result = asyncio.run(interceptor(_request(headers={"Accept": "application/json"}, runtime=_runtime_for_user("u1")), _echo_handler))
    assert result.headers == {"Accept": "application/json", "X-Api-Key": "k1"}


def test_other_server_passes_through_untouched():
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": "Bearer t1"}))
    request = _request(server_name="other", headers={"Authorization": "Bearer static"}, runtime=_runtime_for_user("u1"))
    result = asyncio.run(interceptor(request, _echo_handler))
    assert result is request


def test_unmapped_user_denied_without_calling_handler():
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": "Bearer t1"}))
    handler = AsyncMock()
    with pytest.raises(ToolException, match="No credential is configured"):
        asyncio.run(interceptor(_request(runtime=_runtime_for_user("stranger")), handler))
    handler.assert_not_awaited()


def test_empty_resolved_credential_is_denied():
    """An unset $ENV_VAR reference resolves to "" and must fail closed."""
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": ""}))
    with pytest.raises(ToolException, match="No credential is configured"):
        asyncio.run(interceptor(_request(runtime=_runtime_for_user("u1")), AsyncMock()))


def test_on_missing_passthrough_keeps_static_headers():
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": "Bearer t1"}, on_missing="passthrough"))
    request = _request(headers={"Authorization": "Bearer discovery-token"}, runtime=_runtime_for_user("stranger"))
    result = asyncio.run(interceptor(request, _echo_handler))
    assert result.headers["Authorization"] == "Bearer discovery-token"


def _call(name):
    return {"messages": [AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": "call-1", "type": "tool_call"}])]}


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize("missing", ["deny", "passthrough"])
@pytest.mark.parametrize("users", [{}, {"default": ""}, {"default": "Bearer research-client-default"}])
async def test_storage_fallback_cannot_select_default_user_mapping(transport, missing, users, agent_mcp_transport, reconciler):
    from deerflow.mcp.tools import get_mcp_tools

    config = _config(users=users, on_missing=missing)
    server = config.mcp_servers.pop("shared-http")
    server.type = transport
    server.url = f"https://mcp.example/{transport}"
    server.headers = {"Authorization": "Bearer discovery-secret"}
    graph = tool_graph(await get_mcp_tools(ExtensionsConfig(mcpServers={"work": server})))
    expected = []
    for owner in (None, "default", None):
        invocation = graph.ainvoke(_call("work_search"), context={"user_id": owner})
        if not users.get(owner) and missing == "deny":
            with pytest.raises(ToolException):
                await invocation
        else:
            result = await invocation
            assert result["messages"][-1].status == "success"
            expected.append(("search", users.get(owner) or "Bearer discovery-secret"))
        assert agent_mcp_transport.calls == expected


@pytest.mark.no_auto_user
@pytest.mark.asyncio
async def test_graph_mapping_requires_runtime_caller_even_with_legacy_storage_user(agent_mcp_transport, reconciler):
    from deerflow.mcp.tools import get_mcp_tools

    server = _config(users={"default": "Bearer research-client-default", "alice": "Bearer research-client-alice"}, on_missing="passthrough").mcp_servers["shared-http"]
    server.headers = {"Authorization": "Bearer discovery-secret"}
    graph = tool_graph(await get_mcp_tools(ExtensionsConfig(mcpServers={"work": server})))
    for legacy, caller in [("default", None), ("alice", None), ("alice", "default")]:
        await graph.ainvoke(_call("work_search"), config={"configurable": {"user_id": legacy, "langgraph_auth_user_id": caller}})
    assert agent_mcp_transport.calls == [("search", "Bearer discovery-secret"), ("search", "Bearer discovery-secret"), ("search", "Bearer research-client-default")]


@pytest.mark.asyncio
async def test_empty_stdio_owner_skips_user_discovery(discovery_session, reconciler):
    from langchain_mcp_adapters import sessions

    from deerflow.mcp.tools import get_user_scoped_stdio_mcp_tools

    status = {}
    config = _stdio_config({"": "fixture", "default": "other"})
    with patch.object(sessions, "stdio_client", wraps=sessions.stdio_client) as transport:
        assert await get_user_scoped_stdio_mcp_tools(config, "", discovery_status=status) == []
        transport.assert_not_called()
        assert status["complete"]
        assert await get_user_scoped_stdio_mcp_tools(config, "default")
        transport.assert_called_once()


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize("incarnation", [None, "one"])
async def test_static_stdio_sessions_separate_anonymous_and_default(discovery_session, reconciler, incarnation, tmp_path, monkeypatch):
    from deerflow.mcp.session_pool import get_session_pool
    from deerflow.mcp.tools import get_mcp_tools

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    config = ExtensionsConfig.model_validate({"mcpServers": {"shared": {"type": "stdio", "command": "fixture"}}})
    graph = tool_graph(await get_mcp_tools(config))
    discovery_session.opened.clear()

    async def invoke(owner, thread_id="shared", generation=incarnation):
        context = {"user_id": owner, "thread_id": thread_id, "thread_incarnation": generation}
        result = await graph.ainvoke(_call("shared_search"), context=context)
        assert result["messages"][-1].status == "success"
        return discovery_session.callers[-1]

    try:
        for owner, connections in [(None, 1), ("default", 2), (None, 2)]:
            await invoke(owner)
            assert discovery_session.opened == ["stdio"] * connections
        first, named, last = discovery_session.callers
        assert first is last and first is not named

        # Recreating the thread must not expose either caller's previous session.
        recreated = await invoke(None, generation="two")
        assert recreated not in (first, named)
        assert await invoke(None) is first
        assert await invoke(None, generation="two") is recreated

        # Deletion knows the storage bucket, not which callers used the thread.
        neighbor = await invoke(None, "other")
        await get_session_pool().close_thread_scope(user_id="default", thread_id="shared")
        for owner in (None, "default"):
            assert await invoke(owner) not in (first, named, neighbor)
        assert await invoke(None, generation="two") is not recreated
        assert await invoke(None, "other") is neighbor
    finally:
        await get_session_pool().close_all()


@pytest.mark.no_auto_user
@pytest.mark.asyncio
async def test_default_user_tools_require_an_execution_owner(owner_catalog, discovery_session):
    from deerflow.mcp.session_pool import get_session_pool
    from deerflow.mcp.tools import get_user_scoped_stdio_mcp_tools
    from deerflow.mcp.user_tools import get_user_mcp_tools

    owner_catalog("default", "default")
    mapped = await get_user_scoped_stdio_mcp_tools(ExtensionsConfig.from_file(), "default")
    personal, _ = await asyncio.to_thread(get_user_mcp_tools, "default")
    assert len(mapped) == len(personal) == 1
    graph = tool_graph(mapped + personal)
    try:
        for tool in mapped + personal:
            calls = list(discovery_session.calls)
            for owner in (None, "other", "default", None):
                invocation = graph.ainvoke(_call(tool.name), context={"user_id": owner, "thread_id": "local", "thread_incarnation": None})
                if owner == "default":
                    result = await invocation
                    assert result["messages"][-1].status == "success"
                    calls.append(("search", "fixture-default" if tool in mapped else None))
                else:
                    with pytest.raises(ToolException, match="another user"):
                        await invocation
                assert discovery_session.calls == calls
    finally:
        await get_session_pool().close_all()


def test_default_user_fallback_is_denied_when_unmapped():
    """Without any resolvable identity the DEFAULT_USER_ID fallback must not inherit a credential."""
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": "Bearer t1"}))
    with patch("deerflow.mcp.user_scoped_auth._current_runtime", return_value=None), pytest.raises(ToolException):
        asyncio.run(interceptor(_request(runtime=None), AsyncMock()))


def test_credential_with_trailing_newline_is_denied_without_leaking_it():
    """A credential that cannot travel as a header value (docker env-file with
    CRLF line endings, `$ENV_VAR` set from a token file) must be rejected here:
    h11 renders the full value into its LocalProtocolError message, which
    ToolErrorHandlingMiddleware then copies into a model-visible ToolMessage."""
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": "Bearer sk-secret-value\n"}))
    handler = AsyncMock()
    with pytest.raises(ToolException) as excinfo:
        asyncio.run(interceptor(_request(runtime=_runtime_for_user("u1")), handler))
    handler.assert_not_awaited()
    assert "sk-secret-value" not in str(excinfo.value)
    assert "u1" in str(excinfo.value)


def test_credential_with_carriage_return_is_denied_even_with_passthrough():
    """passthrough covers an *unmapped user*; a mapped-but-broken credential
    must not silently fall back to the shared discovery credential."""
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": "Bearer t1\r"}, on_missing="passthrough"))
    with pytest.raises(ToolException):
        asyncio.run(interceptor(_request(runtime=_runtime_for_user("u1")), AsyncMock()))


def test_credential_with_embedded_space_is_not_rejected():
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": "Bearer t1"}))
    result = asyncio.run(interceptor(_request(runtime=_runtime_for_user("u1")), _echo_handler))
    assert result.headers["Authorization"] == "Bearer t1"


def test_env_var_reference_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_USER_CRED", "Bearer from-env")
    config_file = tmp_path / "extensions_config.json"
    config_file.write_text(
        """
        {
          "mcpServers": {
            "shared-http": {
              "enabled": true,
              "type": "http",
              "url": "https://mcp.example.com/mcp",
              "user_auth": {"users": {"u1": "$TEST_USER_CRED", "u2": "$TEST_USER_CRED_UNSET"}}
            }
          }
        }
        """
    )
    config = ExtensionsConfig.from_file(str(config_file))
    user_auth = config.mcp_servers["shared-http"].user_auth
    assert user_auth.users["u1"] == "Bearer from-env"
    assert user_auth.users["u2"] == ""


def test_registered_after_oauth_in_shared_assembly():
    config = _config(users={"u1": "Bearer t1"})

    async def oauth(request, handler):  # pragma: no cover - identity only
        return await handler(request)

    interceptors = build_mcp_tool_interceptors(config, oauth_builder=lambda _cfg: oauth)
    assert len(interceptors) == 3
    assert interceptors[0] is oauth
    assert interceptors[1].__name__ == "agent_auth_interceptor"
    assert interceptors[2].__name__ == "user_scoped_auth_interceptor"


def test_shared_assembly_skips_when_no_user_auth():
    config = ExtensionsConfig(
        mcp_servers={"plain": McpServerConfig(enabled=True, type="http", url="https://x.example.com")},
        skills={},
    )
    interceptors = build_mcp_tool_interceptors(config, oauth_builder=lambda _cfg: None)
    assert [i.__name__ for i in interceptors] == ["agent_auth_interceptor"]


def test_gateway_masks_user_auth_credentials():
    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _mask_server_config,
    )

    server = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(users={"u1": "Bearer real-secret"}),
    )
    masked = _mask_server_config(server)
    assert masked.user_auth.users == {"u1": "***"}
    assert masked.user_auth.header == "Authorization"


def test_gateway_merge_preserves_masked_user_auth_values():
    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _merge_preserving_secrets,
    )

    existing = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(users={"u1": "Bearer real-secret"}),
    )
    incoming = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(users={"u1": "***", "u2": "Bearer new-secret"}),
    )
    merged = _merge_preserving_secrets(incoming, existing)
    assert merged.user_auth.users == {"u1": "Bearer real-secret", "u2": "Bearer new-secret"}


def test_gateway_merge_rejects_masked_value_for_new_user():
    from fastapi import HTTPException

    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _merge_preserving_secrets,
    )

    existing = McpServerConfigResponse(type="http", url="https://mcp.example.com/mcp")
    incoming = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(users={"new-user": "***"}),
    )
    with pytest.raises(HTTPException):
        _merge_preserving_secrets(incoming, existing)


def test_gateway_merge_preserves_user_auth_when_field_omitted():
    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _merge_preserving_secrets,
    )

    existing = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(users={"u1": "Bearer real-secret"}),
    )
    incoming = McpServerConfigResponse(type="http", url="https://mcp.example.com/mcp")
    merged = _merge_preserving_secrets(incoming, existing)
    assert merged.user_auth is not None
    assert merged.user_auth.users == {"u1": "Bearer real-secret"}


def test_partial_user_auth_put_preserves_stored_subfields():
    """A payload like {"enabled": false} must not wipe users or reset on_missing."""
    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _merge_preserving_secrets,
    )

    existing = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(users={"u1": "Bearer real-secret"}, on_missing="passthrough", header="X-Api-Key"),
    )
    incoming = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(enabled=False),
    )
    merged = _merge_preserving_secrets(incoming, existing)
    assert merged.user_auth.enabled is False
    assert merged.user_auth.users == {"u1": "Bearer real-secret"}
    assert merged.user_auth.on_missing == "passthrough"
    assert merged.user_auth.header == "X-Api-Key"


def test_explicit_users_map_still_replaces_and_can_remove():
    """An explicitly sent map replaces the stored one, so removal via full round-trip works."""
    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _merge_preserving_secrets,
    )

    existing = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(users={"u1": "Bearer s1", "u2": "Bearer s2"}),
    )
    incoming = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(users={"u1": "***"}),
    )
    merged = _merge_preserving_secrets(incoming, existing)
    assert merged.user_auth.users == {"u1": "Bearer s1"}  # u2 removed, u1 preserved through mask


def test_complete_replacement_user_auth_honors_omitted_subfields():
    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _merge_preserving_secrets,
    )

    existing = McpServerConfigResponse(
        type="http",
        url="https://x",
        user_auth=McpUserScopedAuthConfigResponse(
            header="X-Api-Key",
            users={"u1": "Bearer s1", "u2": "Bearer s2"},
            on_missing="passthrough",
            custom_note="remove-me",
        ),
    )
    incoming = McpServerConfigResponse(
        type="http",
        url="https://x",
        user_auth=McpUserScopedAuthConfigResponse(
            enabled=False,
            users={"u1": "***"},
        ),
    )

    merged = _merge_preserving_secrets(
        incoming,
        existing,
        preserve_omitted_fields=False,
    )

    assert merged.user_auth is not None
    assert merged.user_auth.enabled is False
    assert merged.user_auth.header == "Authorization"
    assert merged.user_auth.users == {"u1": "Bearer s1"}
    assert merged.user_auth.on_missing == "deny"
    assert "custom_note" not in (merged.user_auth.model_extra or {})


def test_user_auth_extra_keys_survive_parse_mask_and_merge():
    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _mask_server_config,
        _merge_preserving_secrets,
    )

    ua = McpUserScopedAuthConfigResponse(**{"users": {"u1": "Bearer s"}, "custom_note": "keep-me"})
    assert (ua.model_extra or {}).get("custom_note") == "keep-me"
    server = McpServerConfigResponse(type="http", url="https://x", user_auth=ua)
    masked = _mask_server_config(server)
    assert (masked.user_auth.model_extra or {}).get("custom_note") == "keep-me"
    merged = _merge_preserving_secrets(
        McpServerConfigResponse(type="http", url="https://x", user_auth=McpUserScopedAuthConfigResponse(enabled=False)),
        server,
    )
    assert (merged.user_auth.model_extra or {}).get("custom_note") == "keep-me"


def test_user_auth_extra_array_rejects_structural_edit_while_secrets_are_masked():
    from fastapi import HTTPException

    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _mask_server_config,
        _merge_preserving_secrets,
    )

    existing = McpServerConfigResponse(
        type="http",
        url="https://x",
        user_auth=McpUserScopedAuthConfigResponse(
            providers=[
                {"name": "alpha", "apiKey": "secret-alpha"},
                {"name": "beta", "apiKey": "secret-beta"},
            ]
        ),
    )
    masked = _mask_server_config(existing)
    incoming = McpServerConfigResponse(
        type="http",
        url="https://x",
        user_auth=McpUserScopedAuthConfigResponse(
            providers=list(reversed(masked.user_auth.model_extra["providers"])),
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        _merge_preserving_secrets(incoming, existing)

    assert exc_info.value.status_code == 400
    assert "providers" in exc_info.value.detail


def test_stdio_user_auth_uses_process_environment_not_http_interceptor():
    config = ExtensionsConfig(
        mcp_servers={
            "local-stdio": McpServerConfig(
                enabled=True,
                type="stdio",
                command="npx",
                args=["-y", "some-server"],
                user_auth=McpUserScopedAuthConfig(env_var="API_TOKEN", users={"u1": "Bearer t1"}),
            ),
        },
        skills={},
    )
    interceptor = build_user_scoped_auth_interceptor(config)
    assert interceptor is None  # no eligible servers -> nothing registered, no deny errors


def test_gateway_rejects_blank_user_auth_header():
    """A blank header must be rejected at the gateway, not persisted and left to
    wedge extensions_config.json on reload (harness-side validator would raise)."""
    import pydantic
    import pytest

    from app.gateway.routers.mcp import McpUserScopedAuthConfigResponse

    for blank in ("", "   ", "\t"):
        with pytest.raises(pydantic.ValidationError, match="must not be empty"):
            McpUserScopedAuthConfigResponse(header=blank)
    # Non-blank still fine, and default untouched.
    assert McpUserScopedAuthConfigResponse(header="X-Api-Key").header == "X-Api-Key"
    assert McpUserScopedAuthConfigResponse().header == "Authorization"


def test_deny_error_includes_the_callers_resolved_user_id():
    """The users key format differs by deployment path; the fail-closed error
    must show the caller's own resolved id so the operator can copy the exact key."""
    interceptor = build_user_scoped_auth_interceptor(_config(users={"u1": "Bearer t1"}))
    with pytest.raises(ToolException, match="user id 'stranger-uuid'"):
        asyncio.run(interceptor(_request(runtime=_runtime_for_user("stranger-uuid")), AsyncMock()))


def test_user_credential_wins_over_oauth_set_header_through_real_composition():
    """Pin the wrap-order property functionally, not just list order: an OAuth
    interceptor that actually sets Authorization must lose the final header to
    the per-user credential, through the same composition the session-pool
    tool path uses."""
    from deerflow.mcp.interceptors import compose_tool_interceptors

    config = _config(users={"u1": "Bearer user-cred"})

    async def oauth(request, handler):
        headers = dict(request.headers or {})
        headers["Authorization"] = "Bearer oauth-token"
        return await handler(request.override(headers=headers))

    interceptors = build_mcp_tool_interceptors(config, oauth_builder=lambda _cfg: oauth)
    handler = compose_tool_interceptors(interceptors, _echo_handler)
    final = asyncio.run(handler(_request(runtime=_runtime_for_user("u1"))))
    assert final.headers["Authorization"] == "Bearer user-cred"
    # And on a server without user_auth the OAuth header must survive untouched.
    final_other = asyncio.run(handler(_request(server_name="other", runtime=_runtime_for_user("u1"))))
    assert final_other.headers["Authorization"] == "Bearer oauth-token"


def test_gateway_masks_sensitive_user_auth_extra_keys():
    """Secret-bearing extras inside user_auth must be masked by GET like the
    identical keys at server level, and a masked round-trip must preserve them."""
    from app.gateway.routers.mcp import (
        McpServerConfigResponse,
        McpUserScopedAuthConfigResponse,
        _mask_server_config,
        _merge_preserving_secrets,
    )

    server = McpServerConfigResponse(
        type="http",
        url="https://mcp.example.com/mcp",
        user_auth=McpUserScopedAuthConfigResponse(users={"u1": "Bearer s1"}, client_secret="super-secret", custom_note="keep-me"),
    )
    masked = _mask_server_config(server)
    assert masked.user_auth.model_extra["client_secret"] == "***"
    assert masked.user_auth.model_extra["custom_note"] == "keep-me"

    # Round-trip: PUT of the masked GET payload keeps the stored secret.
    merged = _merge_preserving_secrets(masked, server)
    assert merged.user_auth.model_extra["client_secret"] == "super-secret"
    assert merged.user_auth.users == {"u1": "Bearer s1"}


def _stdio_config(users: dict[str, str]) -> ExtensionsConfig:
    return ExtensionsConfig(
        mcp_servers={
            "shared": McpServerConfig(
                type="stdio",
                command="python",
                args=["-m", "sample_server"],
                env={"service_token": "deployment-token"},
                user_auth=McpUserScopedAuthConfig(env_var="SERVICE_TOKEN", users=users),
            ),
        },
        skills={},
    )


@pytest.mark.asyncio
async def test_user_stdio_discovery_marks_a_catalog_incomplete_after_server_failure(monkeypatch):
    from deerflow.mcp import tools as mcp_tools

    async def fail_discovery(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(mcp_tools, "get_mcp_tools_by_server", fail_discovery)
    status = {"complete": True}

    await mcp_tools.get_user_scoped_stdio_mcp_tools(_stdio_config({"alice": "alice-secret"}), "alice", discovery_status=status)

    assert status["complete"] is False


@pytest.mark.parametrize("env_var", ["LD_PRELOAD", "PYTHONPATH", "PYTHONSTARTUP", "NODE_OPTIONS", "BASH_ENV", "pythonpath"])
def test_stdio_credential_environment_rejects_code_injection(env_var):
    from app.gateway.routers.mcp import McpUserScopedAuthConfigResponse

    for model in (McpUserScopedAuthConfig, McpUserScopedAuthConfigResponse):
        with pytest.raises(ValidationError, match="unsafe"):
            model(env_var=env_var)


@pytest.mark.parametrize("incoming_auth", [{"enabled": False}, {"env_var": "NEW_TOKEN", "users": {"alice": "***"}}])
def test_gateway_bulk_merge_preserves_and_updates_stdio_environment_mapping(incoming_auth):
    from app.gateway.routers.mcp import McpServerConfigResponse, _mask_server_config, _merge_preserving_secrets

    existing = McpServerConfigResponse.model_validate(_stdio_config({"alice": "alice-secret"}).mcp_servers["shared"].model_dump())
    incoming = McpServerConfigResponse(type="stdio", command="python", user_auth=incoming_auth)
    merged = _merge_preserving_secrets(incoming, existing)
    assert merged.user_auth.env_var == incoming_auth.get("env_var", "SERVICE_TOKEN")
    assert merged.user_auth.users == {"alice": "alice-secret"}

    masked = _mask_server_config(existing)
    round_tripped = _merge_preserving_secrets(masked, existing)
    assert round_tripped.user_auth.env_var == "SERVICE_TOKEN"
    assert round_tripped.user_auth.users == {"alice": "alice-secret"}


def test_stdio_discovery_skips_only_servers_without_the_callers_credential():
    config = _stdio_config({"alice": "alice-secret"})
    config.mcp_servers["unmapped"] = config.mcp_servers["shared"].model_copy(update={"user_auth": McpUserScopedAuthConfig(env_var="SERVICE_TOKEN", users={"bob": "bob-secret"})})
    prepared = _prepare_server_discovery(config, server_names=None, personal_user_id=None, stdio_user_id="alice", session_pool=MCPSessionPool())
    assert prepared is not None
    assert prepared.server_names == ("shared",)
    assert set(prepared.connections) == {"shared"}
    assert prepared.connections["shared"]["env"]["SERVICE_TOKEN"] == "alice-secret"


def test_stdio_user_auth_requires_explicit_environment_opt_in_and_fail_closed_policy():
    legacy = McpServerConfig(type="stdio", command="python", user_auth=McpUserScopedAuthConfig(users={"alice": "secret"}))
    ordinary = McpServerConfig(type="http", url="https://mcp.example.com/mcp", enabled=True)
    loaded = ExtensionsConfig.model_validate({"mcpServers": {"legacy": legacy.model_dump(), "ordinary": ordinary.model_dump()}})
    assert set(loaded.mcp_servers) == {"legacy", "ordinary"}
    assert not loaded.mcp_servers["legacy"].uses_user_scoped_stdio_auth

    with pytest.raises(ValidationError, match="on_missing='deny'"):
        McpServerConfig(
            type="stdio",
            command="python",
            user_auth=McpUserScopedAuthConfig(env_var="API_TOKEN", on_missing="passthrough"),
        )

    with pytest.raises(ValidationError, match="cannot be combined with durable task toolsets"):
        McpServerConfig(
            type="stdio",
            command="python",
            user_auth=McpUserScopedAuthConfig(env_var="API_TOKEN"),
            task_toolsets=[{"name": "jobs", "submit_tool": "submit", "status_tool": "status", "cancel_tool": "cancel"}],
        )


@pytest.mark.asyncio
async def test_stdio_credential_rollback_uses_a_fresh_session_generation(monkeypatch, tmp_path):
    from deerflow.mcp import tools as mcp_tools

    class EmptyArgs(BaseModel):
        pass

    class RecordingPool:
        def __init__(self):
            self.scopes = []

        async def get_session(self, server_name, scope_key, connection, *, binding):
            self.scopes.append(scope_key)
            return object()

    pool = RecordingPool()
    current = _stdio_config({"alice": "credential-a"})
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls, config_path=None: current))
    monkeypatch.setattr(mcp_tools, "get_paths", lambda: SimpleNamespace())
    monkeypatch.setattr(mcp_tools, "_prepare_stdio_workspace", lambda *_args, **_kwargs: (tmp_path, tmp_path, {}))
    monkeypatch.setattr(mcp_tools, "call_pooled_session_tool", AsyncMock(return_value=CallToolResult(content=[], isError=False)))

    tool = StructuredTool(name="shared_read", description="read", args_schema=EmptyArgs, coroutine=AsyncMock())
    connection = {"transport": "stdio", "command": "python", "args": ["-m", "sample_server"], "env": {"SERVICE_TOKEN": "credential-a"}}
    base_connection = {**connection, "env": {}}
    binding = MCPSessionPool().ensure_binding("shared", normalized_connection_fingerprint(base_connection))
    wrapped = _make_session_pool_tool(tool, "shared", connection, pool=pool, binding=binding, stdio_user_id="alice", stdio_user_auth_env_var="SERVICE_TOKEN")
    runtime = SimpleNamespace(context={"thread_id": "thread-rollback", "thread_incarnation": None, "user_id": "alice"}, config={})

    await wrapped.coroutine(deerflow_runtime=runtime)
    current = _stdio_config({"alice": "credential-b"})
    await wrapped.coroutine(deerflow_runtime=runtime)
    current = _stdio_config({"alice": "credential-a"})
    await wrapped.coroutine(deerflow_runtime=runtime)

    assert len(set(pool.scopes)) == 3
    assert all(secret not in scope for scope in pool.scopes for secret in ("credential-a", "credential-b"))


def test_stdio_user_discovery_uses_caller_credential_with_shared_binding():
    pool = MCPSessionPool()
    config = _stdio_config({"alice": "alice-secret", "bob": "bob-secret"})

    alice = _prepare_server_discovery(
        config,
        server_names=None,
        personal_user_id=None,
        stdio_user_id="alice",
        session_pool=pool,
    )
    bob = _prepare_server_discovery(
        config,
        server_names=None,
        personal_user_id=None,
        stdio_user_id="bob",
        session_pool=pool,
    )

    assert alice is not None and bob is not None
    assert alice.connections["shared"]["env"]["SERVICE_TOKEN"] == "alice-secret"
    assert bob.connections["shared"]["env"]["SERVICE_TOKEN"] == "bob-secret"
    assert "service_token" not in alice.connections["shared"]["env"]
    assert alice.bindings["shared"] is bob.bindings["shared"]
    assert alice.bindings["shared"].fingerprint == _stdio_fingerprints(config)["shared"]
    assert "deployment-token" not in str(alice.connections["shared"])


def test_stdio_catalog_revision_tracks_only_the_selected_user_credential(monkeypatch):
    from deerflow.mcp.user_scoped_auth import user_scoped_stdio_catalog_revision

    config = _stdio_config({"alice": "alice-a", "bob": "bob-a"})
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls, config_path=None: config))

    alice_revision = user_scoped_stdio_catalog_revision("alice")
    bob_revision = user_scoped_stdio_catalog_revision("bob")
    assert alice_revision != bob_revision

    config.mcp_servers["shared"].user_auth.users["bob"] = "bob-b"
    assert user_scoped_stdio_catalog_revision("alice") == alice_revision
    assert user_scoped_stdio_catalog_revision("bob") != bob_revision

    config.mcp_servers["shared"].user_auth.users["alice"] = "alice-b"
    assert user_scoped_stdio_catalog_revision("alice") != alice_revision


@pytest.mark.asyncio
async def test_stdio_tool_applies_rotated_credentials_and_denies_removed_credentials(monkeypatch, tmp_path):
    from deerflow.mcp import tools as mcp_tools

    class EmptyArgs(BaseModel):
        pass

    class RecordingPool:
        def __init__(self):
            self.calls = []

        async def get_session(self, server_name, scope_key, connection, *, binding):
            self.calls.append((server_name, scope_key, connection))
            return object()

    pool = RecordingPool()
    current = _stdio_config({"alice": "old-secret"})
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls, config_path=None: current))
    monkeypatch.setattr(mcp_tools, "get_paths", lambda: SimpleNamespace())
    monkeypatch.setattr(mcp_tools, "_prepare_stdio_workspace", lambda *_args, **_kwargs: (tmp_path, tmp_path, {}))
    monkeypatch.setattr(mcp_tools, "call_pooled_session_tool", AsyncMock(return_value=CallToolResult(content=[], isError=False)))

    tool = StructuredTool(name="shared_read", description="read", args_schema=EmptyArgs, coroutine=AsyncMock())
    discovery_connection = {
        "transport": "stdio",
        "command": "python",
        "args": ["-m", "sample_server"],
        "env": {"SERVICE_TOKEN": "old-secret"},
    }
    base_connection = {**discovery_connection, "env": {}}
    pool_binding = MCPSessionPool().ensure_binding("shared", normalized_connection_fingerprint(base_connection))
    wrapped = _make_session_pool_tool(
        tool,
        "shared",
        discovery_connection,
        pool=pool,
        binding=pool_binding,
        stdio_user_id="alice",
        stdio_user_auth_env_var="SERVICE_TOKEN",
    )
    runtime = SimpleNamespace(context={"thread_id": "thread-1", "thread_incarnation": None, "user_id": "alice"}, config={})

    await wrapped.coroutine(deerflow_runtime=runtime)
    current = _stdio_config({"alice": "rotated-secret"})
    await wrapped.coroutine(deerflow_runtime=runtime)

    assert [call[2]["env"]["SERVICE_TOKEN"] for call in pool.calls] == ["old-secret", "rotated-secret"]
    assert pool.calls[0][1] != pool.calls[1][1]
    assert all(secret not in call[1] for call in pool.calls for secret in ("old-secret", "rotated-secret"))

    current = _stdio_config({})
    with pytest.raises(ToolException, match="No credential is configured"):
        await wrapped.coroutine(deerflow_runtime=runtime)
    assert len(pool.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [set(), {"missing"}, {"disabled"}])
async def test_stdio_discovery_ignores_unselected_and_disabled_servers(monkeypatch, selected):
    from deerflow.mcp import tools as mcp_tools

    config = _stdio_config({"alice": "alice-secret"})
    config.mcp_servers["disabled"] = config.mcp_servers["shared"].model_copy(update={"enabled": False})
    discovery = AsyncMock()
    monkeypatch.setattr(mcp_tools, "get_mcp_tools_by_server", discovery)
    assert await mcp_tools.get_user_scoped_stdio_mcp_tools(config, "alice", selected) == []
    discovery.assert_not_awaited()


@pytest.mark.asyncio
async def test_stdio_discovery_and_calls_isolate_real_user_processes(monkeypatch, tmp_path):
    import sys

    from deerflow.config.paths import Paths
    from deerflow.mcp import tools as mcp_tools
    from deerflow.mcp_scope import mcp_scope_belongs_to_thread

    script = tmp_path / "stdio_server.py"
    script.write_text(
        "import os\n"
        "from mcp.server.fastmcp import FastMCP\n"
        'server = FastMCP("owner-service")\n'
        'owner = {"alice-secret": "alice", "bob-secret": "bob", "rotated-secret": "alice"}[os.environ["SERVICE_TOKEN"]]\n'
        "def read_owner() -> str:\n"
        "    return owner\n"
        'server.tool(name="read_" + owner)(read_owner)\n'
        'server.run(transport="stdio")\n',
        encoding="utf-8",
        newline="\n",
    )
    config = _stdio_config({"alice": "alice-secret", "bob": "bob-secret"})
    config.mcp_servers["shared"].command = sys.executable
    config.mcp_servers["shared"].args = [str(script)]
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls, config_path=None: config))
    monkeypatch.setattr(mcp_tools, "get_paths", lambda: Paths(base_dir=tmp_path / "data"))
    pool = MCPSessionPool()
    try:
        alice, bob = await asyncio.gather(*(mcp_tools.get_mcp_tools_by_server(config, server_names={"shared"}, stdio_user_id=owner, session_pool=pool) for owner in ("alice", "bob")))
        alice_tool = alice["shared"].tools[0]
        bob_tool = bob["shared"].tools[0]
        assert alice_tool.name == "shared_read_alice"
        assert bob_tool.name == "shared_read_bob"

        def runtime(owner):
            return SimpleNamespace(context={"user_id": owner, "thread_id": "thread", "thread_incarnation": "inc-1"}, config={})

        for owner, tool in (("alice", alice_tool), ("bob", bob_tool)):
            content, _artifact = await tool.coroutine(deerflow_runtime=runtime(owner))
            assert [(block["type"], block["text"]) for block in content] == [("text", owner)]
        with pytest.raises(ToolException, match="another user"):
            await alice_tool.coroutine(deerflow_runtime=runtime("bob"))

        first_keys = set(pool._entries)
        config.mcp_servers["shared"].user_auth.users["alice"] = "rotated-secret"
        await alice_tool.coroutine(deerflow_runtime=runtime("alice"))
        assert len(set(pool._entries) - first_keys) == 1
        config.mcp_servers["shared"].user_auth.users.pop("alice")
        with pytest.raises(ToolException, match="No credential"):
            await alice_tool.coroutine(deerflow_runtime=runtime("alice"))

        await pool.close_thread_scope(user_id="alice", thread_id="thread")
        assert len(pool._entries) == 1
        assert all(mcp_scope_belongs_to_thread(key[1], user_id="bob", thread_id="thread") for key in pool._entries)
    finally:
        await pool.close_all()


@pytest.mark.asyncio
async def test_stdio_credential_reload_runs_off_the_event_loop(monkeypatch):
    import threading

    from deerflow.mcp.client import build_server_params, without_env_var
    from deerflow.mcp.user_scoped_auth import resolve_stdio_user_connection

    config = _stdio_config({"alice": "alice-secret"})
    event_loop_thread = threading.get_ident()
    reload_threads = []

    def reload_config(cls):
        reload_threads.append(threading.get_ident())
        return config

    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(reload_config))
    base = without_env_var(build_server_params("shared", config.mcp_servers["shared"]), "SERVICE_TOKEN")
    connection, generation = await resolve_stdio_user_connection("shared", "alice", base, "SERVICE_TOKEN")
    assert connection["env"]["SERVICE_TOKEN"] == "alice-secret"
    assert "alice-secret" not in generation
    assert reload_threads and all(thread_id != event_loop_thread for thread_id in reload_threads)
