"""MCP client using langchain-mcp-adapters."""

import logging
from datetime import timedelta
from typing import Any

from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig

logger = logging.getLogger(__name__)


def _resolve_timeout(seconds: float, http: bool) -> float | timedelta:
    """Clamp a timeout to [1, 3600]s and return the type the adapter expects.

    langchain-mcp-adapters uses ``timedelta`` for the streamable-http ("http")
    transport and ``float`` seconds for the "sse" transport.
    """
    clamped = max(1.0, min(3600.0, float(seconds)))
    return timedelta(seconds=clamped) if http else clamped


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
        # Add environment variables if present
        if config.env:
            params["env"] = config.env
    elif transport_type in ("sse", "http"):
        if not config.url:
            raise ValueError(f"MCP server '{server_name}' with {transport_type} transport requires 'url' field")
        params["url"] = config.url
        # Add headers if present
        if config.headers:
            params["headers"] = config.headers
        # Optional per-server timeout override (adapter expects timedelta for
        # streamable-http "http", float seconds for "sse").
        is_http = transport_type == "http"
        if config.timeout is not None:
            params["timeout"] = _resolve_timeout(config.timeout, is_http)
        if config.sse_read_timeout is not None:
            params["sse_read_timeout"] = _resolve_timeout(config.sse_read_timeout, is_http)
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
    enabled_servers = extensions_config.get_enabled_mcp_servers()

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
