"""MCP requests, discovery, and session lifetimes for interactive and durable calls."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, TypedDict, Unpack

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, PaginatedRequestParams, Tool

from deerflow.mcp.headers import apply_header_overrides

logger = logging.getLogger(__name__)
_ENV_REF = re.compile(r"\$\{([^}]+)\}")


class _RequestOverrides(TypedDict, total=False):
    name: str
    args: dict[str, Any]
    headers: dict[str, Any] | None


@dataclass
class MCPToolCallRequest:
    """Interceptors replace call data while retaining the server and runtime."""

    name: str
    args: dict[str, Any]
    server_name: str
    headers: dict[str, Any] | None = None
    runtime: Any = None

    def override(self, **overrides: Unpack[_RequestOverrides]) -> MCPToolCallRequest:
        return replace(self, **overrides)


def _stdio_parameters(
    *,
    command: str,
    args: list[str],
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    encoding: str = "utf-8",
    encoding_error_handler: Literal["strict", "ignore", "replace"] = "strict",
) -> StdioServerParameters:
    if env is not None:
        # Expand only braced references in values. Bare dollar signs may be part of a secret.
        env = {key: _ENV_REF.sub(lambda match: os.environ.get(match[1], match[0]), value) for key, value in env.items()}
        for key, value in env.items():
            if _ENV_REF.search(value):
                logger.warning("MCP environment variable %r contains an unexpanded reference", key)
    return StdioServerParameters(command=command, args=args, env=env, cwd=cwd, encoding=encoding, encoding_error_handler=encoding_error_handler)


def _seconds(value: float | timedelta) -> float:
    return value.total_seconds() if isinstance(value, timedelta) else value


def _sse(
    *,
    url: str,
    headers: dict[str, Any] | None = None,
    timeout: float | timedelta = 5,
    sse_read_timeout: float | timedelta = 300,
    httpx_client_factory: Callable[..., httpx.AsyncClient] | None = None,
    auth: httpx.Auth | None = None,
) -> AbstractAsyncContextManager[tuple[Any, Any]]:
    options = {} if httpx_client_factory is None else {"httpx_client_factory": httpx_client_factory}
    return sse_client(url, headers=headers, timeout=_seconds(timeout), sse_read_timeout=_seconds(sse_read_timeout), auth=auth, **options)


@asynccontextmanager
async def _streamable_http(
    *,
    url: str,
    headers: dict[str, Any] | None = None,
    timeout: float | timedelta = 30,
    sse_read_timeout: float | timedelta = 300,
    terminate_on_close: bool = True,
    httpx_client_factory: Callable[..., httpx.AsyncClient] | None = None,
    auth: httpx.Auth | None = None,
) -> AsyncIterator[tuple[Any, Any]]:
    # The SDK leaves a caller-supplied client open. Keep it alive through session termination.
    factory = httpx.AsyncClient if httpx_client_factory is None else httpx_client_factory
    timeouts = httpx.Timeout(_seconds(timeout), read=_seconds(sse_read_timeout))
    async with (
        factory(headers=headers, timeout=timeouts, auth=auth) as client,
        streamable_http_client(url, http_client=client, terminate_on_close=terminate_on_close) as (read, write, _),
    ):
        yield read, write


@asynccontextmanager
async def create_session(connection: Mapping[str, Any]) -> AsyncIterator[ClientSession]:
    """Open an uninitialized session. The caller owns initialization and its timeout."""
    params = dict(connection)
    if "transport" not in params:
        raise ValueError("Configuration error: Missing 'transport' key in server configuration.")
    transport = params.pop("transport")
    session_kwargs = params.pop("session_kwargs", None) or {}

    if transport == "stdio":
        for key in ("command", "args"):
            if key not in params:
                raise ValueError(f"'{key}' parameter is required for stdio connection")
        streams = stdio_client(_stdio_parameters(**params))
    elif transport == "sse":
        if "url" not in params:
            raise ValueError("'url' parameter is required for SSE connection")
        streams = _sse(**params)
    elif transport in ("http", "streamable_http", "streamable-http"):
        if "url" not in params:
            raise ValueError("'url' parameter is required for Streamable HTTP connection")
        streams = _streamable_http(**params)
    elif transport == "websocket":
        if "url" not in params:
            raise ValueError("'url' parameter is required for Websocket connection")
        try:
            from mcp.client.websocket import websocket_client
        except ImportError as exc:
            raise ImportError("Could not import websocket_client. Install 'mcp[ws]' or 'websockets' to use WebSocket connections.") from exc
        streams = websocket_client(**params)
    else:
        raise ValueError(f"Unsupported transport: {transport}. Must be one of: 'stdio', 'sse', 'websocket', 'http', 'streamable_http', 'streamable-http'")

    async with streams as (read, write), ClientSession(read, write, **session_kwargs) as session:
        yield session


_MAX_TOOL_PAGES = 1000


async def list_server_tools(connection: Mapping[str, Any]) -> list[Tool]:
    """Discover every page in one short-lived session. Never publish a partial catalog."""
    tools: list[Tool] = []
    cursor = None
    async with create_session(connection) as session:
        await session.initialize()
        for _ in range(_MAX_TOOL_PAGES):
            page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor) if cursor else None)
            tools.extend(page.tools)
            cursor = page.nextCursor
            if not cursor:
                return tools
    raise RuntimeError(f"Reached max of {_MAX_TOOL_PAGES} iterations while listing tools.")


async def call_remote_tool(
    connection: Mapping[str, Any],
    request: MCPToolCallRequest,
    *,
    session_init_timeout: float | None,
    tool_call_timeout: float | None = None,
    operation: str = "MCP",
) -> CallToolResult:
    """Open a fresh HTTP/SSE session with this call's credentials and timeouts."""
    call_kwargs: dict[str, Any] = {"read_timeout_seconds": timedelta(seconds=tool_call_timeout)} if tool_call_timeout else {}
    effective_connection = dict(connection)
    if request.headers:
        effective_connection["headers"] = apply_header_overrides(
            effective_connection.get("headers") or {},
            dict(request.headers),
        )
    captured: BaseException | None = None
    call_result: CallToolResult | None = None
    # Enter and exit the SDK's AnyIO cancel scopes in the same task.
    try:
        async with (
            asyncio.timeout(session_init_timeout) as init_timeout,
            create_session(effective_connection) as remote_session,
        ):
            await remote_session.initialize()
            # Tool calls have their own independent timeout below.
            init_timeout.reschedule(None)
            try:
                call = remote_session.call_tool(
                    request.name,
                    request.args,
                    **call_kwargs,
                )
                if tool_call_timeout:
                    call_result = await asyncio.wait_for(
                        call,
                        timeout=tool_call_timeout,
                    )
                else:
                    call_result = await call
            except BaseException as exc:  # Propagate the call error after transport cleanup.
                captured = exc
    except TimeoutError:
        if not init_timeout.expired():
            raise
        raise TimeoutError(f"{operation} session initialization for server {request.server_name!r} timed out after {session_init_timeout}s") from None
    if captured is not None:
        raise captured
    if call_result is None:
        raise RuntimeError(f"{operation} tool {request.name!r} returned no result")
    return call_result
