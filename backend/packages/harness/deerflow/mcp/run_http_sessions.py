"""Opt-in Streamable HTTP sessions owned by a single Gateway agent run."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.types import INVALID_REQUEST, CallToolResult, PaginatedRequestParams, ServerNotification, ToolListChangedNotification

from deerflow.mcp.session_pool import MCPSessionPool, call_pooled_session_tool

if TYPE_CHECKING:
    from langchain_mcp_adapters.interceptors import MCPToolCallRequest, ToolCallInterceptor

logger = logging.getLogger(__name__)


class _RunHttpClientSession(ClientSession):
    def __init__(self, read_stream, write_stream, **kwargs: Any) -> None:
        super().__init__(read_stream, write_stream, **kwargs)
        self._tool_list_revision = 0
        self._schema_cache_revision = -1
        self._schema_refresh_lock = asyncio.Lock()

    async def _received_notification(self, notification: ServerNotification) -> None:
        if isinstance(notification.root, ToolListChangedNotification):
            self._tool_list_revision += 1
        await super()._received_notification(notification)

    async def _validate_tool_result(self, name: str, result: CallToolResult) -> None:
        # The SDK invokes this after tools/call returns. Refresh here so a
        # notification received during that call also reaches its validation.
        async with self._schema_refresh_lock:
            if self._schema_cache_revision != self._tool_list_revision:
                await self._refresh_tool_schemas()
            if name not in self._tool_output_schemas:
                logger.warning("Tool %s not listed by server, cannot validate its structured content", name)
                return
            await super()._validate_tool_result(name, result)

    async def _refresh_tool_schemas(self) -> None:
        # ClientSession.list_tools adds to this cache, even on the first page.
        # Clear it so removed entries cannot survive a refresh.
        self._tool_output_schemas.clear()
        revision = self._tool_list_revision
        cursor = None
        for _ in range(1000):
            page = await self.list_tools(params=PaginatedRequestParams(cursor=cursor) if cursor else None)
            if revision != self._tool_list_revision:
                self._tool_output_schemas.clear()
                revision = self._tool_list_revision
                cursor = None
                continue
            cursor = page.nextCursor
            if not cursor:
                self._schema_cache_revision = revision
                return
        raise RuntimeError("MCP tool schema refresh exceeded 1000 tools/list requests")


@asynccontextmanager
async def _create_run_http_session(connection: dict[str, Any]) -> AsyncIterator[ClientSession]:
    from langchain_mcp_adapters.sessions import DEFAULT_STREAMABLE_HTTP_SSE_READ_TIMEOUT, DEFAULT_STREAMABLE_HTTP_TIMEOUT

    timeout = connection.get("timeout", DEFAULT_STREAMABLE_HTTP_TIMEOUT)
    read_timeout = connection.get("sse_read_timeout", DEFAULT_STREAMABLE_HTTP_SSE_READ_TIMEOUT)
    client_factory = connection.get("httpx_client_factory") or httpx.AsyncClient
    async with (
        client_factory(
            headers=connection.get("headers"),
            timeout=httpx.Timeout(timeout.total_seconds() if isinstance(timeout, timedelta) else timeout, read=read_timeout.total_seconds() if isinstance(read_timeout, timedelta) else read_timeout),
            auth=connection.get("auth"),
        ) as client,
        streamable_http_client(connection["url"], http_client=client, terminate_on_close=connection.get("terminate_on_close", True)) as (read, write, _),
        _RunHttpClientSession(read, write, **(connection.get("session_kwargs") or {})) as session,
    ):
        yield session


class _RunSessions:
    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.pool: MCPSessionPool | None = None
        self.closed = False

    def get_pool(self) -> MCPSessionPool:
        if self.closed:
            raise RuntimeError("The MCP session scope for this run has closed")
        if self.pool is None:
            self.pool = MCPSessionPool(session_factory=_create_run_http_session)
        return self.pool

    async def aclose(self) -> None:
        if self.pool is not None:
            started = self.loop.time()
            self.pool.retire_all()
            try:
                async with asyncio.timeout(self.pool.SESSION_CLOSE_TIMEOUT):
                    await self.pool.close_all()
            except TimeoutError:
                logger.warning("Timed out waiting for run-scoped MCP session teardown")
            finally:
                logger.debug("MCP HTTP run session teardown_ms=%.1f", (self.loop.time() - started) * 1000)


_run_sessions: ContextVar[_RunSessions | None] = ContextVar("mcp_run_http_sessions", default=None)


@asynccontextmanager
async def run_http_session_scope() -> AsyncIterator[None]:
    """Bind a fresh scope to this run and drain its owners before exiting."""
    sessions = _RunSessions()
    token = _run_sessions.set(sessions)
    try:
        yield
    finally:
        sessions.closed = True
        _run_sessions.reset(token)
        if sessions.pool is not None:
            from deerflow.runtime.runs.stream_cleanup import close_agent_stream

            await close_agent_stream(sessions)


def _http_session_disconnected(error: Exception) -> bool:
    if isinstance(error, httpx.TransportError):
        return True
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in (401, 403, 404, 410)
    # The SDK reports HTTP 404 as "Session terminated" with a positive 32600.
    return isinstance(error, McpError) and error.error.code in (INVALID_REQUEST, -INVALID_REQUEST) and error.error.message == "Session terminated"


def make_run_http_session_interceptor(
    connection: Mapping[str, Any],
    *,
    session_init_timeout: float | None,
) -> ToolCallInterceptor:
    """Use the effective connection after the ordinary credential interceptors."""
    # A rediscovered server may have the same name but different settings.
    # The interceptor is shared by all tools from this discovery only.
    binding_id = uuid4().hex

    async def call(request: MCPToolCallRequest, handler):
        sessions = _run_sessions.get()
        if sessions is None or sessions.loop is not asyncio.get_running_loop():
            return await handler(request)

        # Match the adapter's HTTP header merge. Credential interceptors already
        # reconcile case variants with the configured connection header names.
        headers = {**connection.get("headers", {}), **(request.headers or {})}
        if any(not isinstance(name, str) or not isinstance(value, str) for name, value in headers.items()):
            return await handler(request)
        identity = json.dumps([binding_id, list(headers.items())], separators=(",", ":"))
        scope_key = hashlib.sha256(identity.encode()).hexdigest()
        pool = sessions.get_pool()
        started = sessions.loop.time()
        try:
            async with asyncio.timeout(session_init_timeout):
                session = await pool.get_session(request.server_name, scope_key, {**connection, "headers": headers})
        finally:
            acquired = sessions.loop.time()
            logger.debug("MCP HTTP session server=%s acquire_ms=%.1f", request.server_name, (acquired - started) * 1000)
        try:
            return await call_pooled_session_tool(
                session,
                pool,
                server_name=request.server_name,
                scope_key=scope_key,
                tool_name=request.name,
                arguments=request.args,
                call_kwargs={},
                additional_disconnect=_http_session_disconnected,
            )
        finally:
            logger.debug("MCP HTTP tool server=%s tool=%s call_ms=%.1f", request.server_name, request.name, (sessions.loop.time() - acquired) * 1000)

    return call
