"""Opt-in Streamable HTTP sessions owned by a single Gateway agent run."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx
from mcp.shared.exceptions import McpError
from mcp.types import INVALID_REQUEST

from deerflow.mcp.session_pool import MCPSessionPool, call_pooled_session_tool

if TYPE_CHECKING:
    from langchain_mcp_adapters.interceptors import MCPToolCallRequest, ToolCallInterceptor

logger = logging.getLogger(__name__)


class _RunSessions:
    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.pool: MCPSessionPool | None = None
        self.closed = False

    def get_pool(self) -> MCPSessionPool:
        if self.closed:
            raise RuntimeError("The MCP session scope for this run has closed")
        if self.pool is None:
            self.pool = MCPSessionPool()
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
