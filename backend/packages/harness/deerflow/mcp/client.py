"""MCP client using langchain-mcp-adapters."""

import hashlib
import json
import logging
import threading
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any

from anyio import CancelScope
from anyio.lowlevel import checkpoint

from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig, get_extensions_config
from deerflow.mcp.headers import illegal_header_value_reason
from deerflow.utils.assembly_io import check_assembly_cancelled

logger = logging.getLogger(__name__)


def without_env_var(connection: dict[str, Any], env_var: str) -> dict[str, Any]:
    """Copy a stdio connection without a case-insensitive environment key."""
    result = dict(connection)
    result["env"] = {name: value for name, value in (connection.get("env") or {}).items() if name.casefold() != env_var.casefold()}
    return result


def stdio_binding_fingerprint(connection: dict[str, Any], env_var: str | None = None) -> str:
    """Identify the launch settings and credential policy without user secrets."""
    from deerflow.mcp.session_pool import normalized_connection_fingerprint

    if env_var is None:
        return normalized_connection_fingerprint(connection)
    launch_fingerprint = normalized_connection_fingerprint(without_env_var(connection, env_var))
    identity = json.dumps([launch_fingerprint, "user_auth", env_var], ensure_ascii=True)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


type _RequestVerifier = Callable[[], Awaitable[None]]
_http_credential_verifiers: ContextVar[tuple[_RequestVerifier, ...]] = ContextVar("mcp_http_credential_verifiers", default=())


@contextmanager
def bind_mcp_http_credential_verifier(verify: _RequestVerifier) -> Iterator[None]:
    """Keep a prepared credential's authorization attached to its SDK call."""
    token = _http_credential_verifiers.set((*_http_credential_verifiers.get(), verify))
    try:
        yield
    finally:
        _http_credential_verifiers.reset(token)


_verify_http_request: ContextVar[Callable[[_RequestVerifier | None, bool], Awaitable[None]] | None] = ContextVar("verify_mcp_http_request", default=None)


@asynccontextmanager
async def mcp_http_request_scope(verify_discovery: _RequestVerifier | None = None) -> AsyncIterator[None]:
    """Deliver a request guard failure to the task that owns the SDK session."""
    failure: Exception | None = None
    with CancelScope() as scope:

        async def verify(verify_connection: _RequestVerifier | None, closing_session: bool) -> None:
            nonlocal failure
            try:
                check_assembly_cancelled()
                if verify_discovery is not None:
                    await verify_discovery()
                elif verify_connection is not None:
                    await verify_connection()
            except Exception as exc:
                # The SDK handles DELETE as best-effort cleanup. A denied
                # cleanup request must not replace an already completed result.
                if closing_session:
                    raise
                # The SSE writer handles failures in a background task. Cancel
                # the owning operation so its response waiter and stream close.
                if failure is None:
                    failure = exc
                scope.cancel()
                await checkpoint()

        token = _verify_http_request.set(verify)
        try:
            yield
        finally:
            _verify_http_request.reset(token)
    if failure is not None:
        raise failure


def guard_mcp_http_connection(connection: dict[str, Any], verify_connection: _RequestVerifier | None = None) -> None:
    """Check authorization at the actual HTTP request boundary."""
    from mcp.shared._httpx_utils import create_mcp_http_client

    factory = connection.get("httpx_client_factory") or create_mcp_http_client

    async def verify_connection_and_credential() -> None:
        if verify_connection is not None:
            await verify_connection()
        for verify in _http_credential_verifiers.get():
            await verify()
        check_assembly_cancelled()

    async def verify_request(request):
        verify = _verify_http_request.get()
        if verify is not None:
            await verify(verify_connection_and_credential, request.method == "DELETE")
        else:
            await verify_connection_and_credential()

    def guarded_factory(**kwargs):
        client = factory(**kwargs)
        client.event_hooks["request"].append(verify_request)
        return client

    connection["httpx_client_factory"] = guarded_factory


def _deployment_transport_policy(server: McpServerConfig) -> dict[str, Any]:
    policy = server.model_dump(include={"enabled", "type", "url", "headers", "agent_auth", "user_oauth", "oauth", "user_auth", "headers_from_context"})
    if policy["user_auth"] is not None:
        # The per-user interceptor checks the invoking user's mapping. An
        # operator's change to another user's credential need not stop this one.
        policy["user_auth"].pop("users", None)
    return policy


def _current_deployment_mcp_configs() -> tuple[ExtensionsConfig, ExtensionsConfig]:
    """Read the disk catalog and effective policy beyond a run's snapshot."""
    from deerflow.config.app_config import get_app_config, peek_loaded_app_config

    # Validate the disk revision before using the operator's merged policy.
    disk = get_extensions_config(require_current_disk=True)
    app = peek_loaded_app_config(use_runtime_override=False)
    effective = get_app_config(use_runtime_override=False).extensions if app is not None and "extensions" in app.model_fields_set else disk
    return disk, effective


def current_deployment_mcp_server(server_name: str) -> McpServerConfig | None:
    _, effective = _current_deployment_mcp_configs()
    return effective.mcp_servers.get(server_name)


_generation_lock = threading.Lock()
_generation_source: weakref.ReferenceType[ExtensionsConfig] | None = None
_generations: dict[str, str] = {}


def _current_generation(disk: ExtensionsConfig, server_name: str) -> str | None:
    """The lifecycle ledger lives in the same signed document as the servers."""
    from deerflow.mcp.lifecycle import refresh_grant_tokens

    global _generation_source, _generations
    with _generation_lock:
        if _generation_source is None or _generation_source() is not disk:
            _generations = refresh_grant_tokens(disk)
            _generation_source = weakref.ref(disk)
        return _generations.get(server_name)


def deployment_transport_verifier(server_name: str, admitted: McpServerConfig, *, refresh_generation: str | None = None) -> _RequestVerifier:
    """Verify against the current policy of the host that owns the catalog."""
    import asyncio

    from langchain_core.tools import ToolException

    admitted_policy = _deployment_transport_policy(admitted)

    def verify_current_policy() -> None:
        try:
            generation_matches = True
            if refresh_generation is None:
                current = current_deployment_mcp_server(server_name)
            else:
                disk, effective = _current_deployment_mcp_configs()
                current = effective.mcp_servers.get(server_name)
                generation_matches = _current_generation(disk, server_name) == refresh_generation
        except Exception:
            raise ToolException("The deployment MCP credential policy could not be verified") from None
        if not generation_matches or current is None or _deployment_transport_policy(current) != admitted_policy:
            raise ToolException("The deployment MCP connection changed; start a new run")

    async def verify_connection() -> None:
        await asyncio.to_thread(verify_current_policy)

    return verify_connection


def guard_personal_http_connection(connection: dict[str, Any], owner: str, server_name: str) -> None:
    from deerflow.mcp.personal_access import require_current_personal_connection

    async def verify_connection() -> None:
        await require_current_personal_connection(owner, server_name)

    guard_mcp_http_connection(connection, verify_connection)


def build_server_params(server_name: str, config: McpServerConfig) -> dict[str, Any]:
    """Build server parameters for MultiServerMCPClient.

    Args:
        server_name: Name of the MCP server.
        config: Configuration for the MCP server.

    Returns:
        Dictionary of server parameters for langchain-mcp-adapters.
    """
    transport_type = config.type or "stdio"
    params: dict[str, Any] = {"transport": transport_type}

    if transport_type == "stdio":
        if not config.command:
            raise ValueError(f"MCP server '{server_name}' with stdio transport requires 'command' field")
        params["command"] = config.command
        params["args"] = config.args
        if config.cwd:
            params["cwd"] = config.cwd
        # Add environment variables if present
        if config.env:
            params["env"] = config.env
    elif transport_type in ("sse", "http"):
        if not config.url:
            raise ValueError(f"MCP server '{server_name}' with {transport_type} transport requires 'url' field")
        params["url"] = config.url
        if (config.model_extra or {}).get("personal_public_network") is True:
            from deerflow.mcp.personal_network import personal_httpx_client_factory

            params["httpx_client_factory"] = personal_httpx_client_factory
        # Add headers if present
        if config.headers:
            # A statically configured value the transport would refuse gets the
            # same treatment as a request-scoped one: h11 renders the full
            # value into its exception on a line break or surrounding
            # whitespace, which reaches the model through
            # ToolErrorHandlingMiddleware. These values are API keys often
            # enough to be worth refusing here, where build_servers_config
            # already drops just this server and logs the reason.
            for header_name, header_value in config.headers.items():
                reason = illegal_header_value_reason(header_value)
                if reason is not None:
                    raise ValueError(f"MCP server '{server_name}' has a header '{header_name}' that cannot be sent as an HTTP header value: it {reason}")
            params["headers"] = config.headers
    else:
        raise ValueError(f"MCP server '{server_name}' has unsupported transport type: {transport_type}")

    return params


def build_servers_config(extensions_config: ExtensionsConfig) -> dict[str, dict[str, Any]]:
    """Build servers configuration for MultiServerMCPClient.

    Args:
        extensions_config: Extensions configuration containing all MCP servers.

    Returns:
        Dictionary mapping server names to their parameters.
    """
    enabled_servers = extensions_config.get_discoverable_mcp_servers()

    if not enabled_servers:
        logger.info("No enabled MCP servers found")
        return {}

    servers_config = {}
    for server_name, server_config in enabled_servers.items():
        try:
            servers_config[server_name] = build_server_params(server_name, server_config)
            logger.info(f"Configured MCP server: {server_name}")
        except Exception as e:
            logger.error(f"Failed to configure MCP server '{server_name}': {e}")

    return servers_config
