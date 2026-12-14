"""Per-user credential injection for shared MCP servers.

One configured MCP server can serve several DeerFlow users, each authenticated
to the remote service with their own credential. HTTP/SSE servers inject the
credential as a request header. Stdio servers inject it into the configured
child-process environment variable when creating a user-scoped session.

The server entry's static ``headers`` are used only for startup tool discovery
(``tools/list``); they never authenticate a user's tool call when ``user_auth``
is enabled for that server, except under an explicit ``on_missing:
"passthrough"`` opt-out.

Fail-closed by default: an unmapped user (including the anonymous
``DEFAULT_USER_ID`` fallback), or a mapped credential whose ``$ENV_VAR``
reference resolved to an empty string, gets an actionable ``ToolException``
instead of another user's credential or the discovery credential.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
import threading
from typing import Any

from langchain_core.tools import ToolException

from deerflow.config.extensions_config import ExtensionsConfig, McpUserScopedAuthConfig
from deerflow.mcp.client import build_server_params, without_env_var
from deerflow.mcp.credential_store import McpCredentialStoreUnavailable, McpUserCredential, get_mcp_user_credential_store
from deerflow.mcp.headers import (
    apply_header_overrides,
    header_spellings,
    illegal_header_value_reason,
)
from deerflow.mcp.session_pool import normalized_connection_fingerprint
from deerflow.runtime.user_context import resolve_runtime_user_id

logger = logging.getLogger(__name__)
_CREDENTIAL_SCOPE_KEY = secrets.token_bytes(32)
_CREDENTIAL_GENERATIONS_LOCK = threading.Lock()
_CREDENTIAL_GENERATIONS: dict[tuple[str, str, str], tuple[str | None, int]] = {}


def resolve_user_credential(server_name: str, user_id: str, auth: McpUserScopedAuthConfig) -> McpUserCredential | None:
    """Resolve one credential. SQL and key loading require a worker thread."""
    if auth.credential_source == "database":
        return get_mcp_user_credential_store().load(user_id, server_name)
    value = auth.users.get(user_id, "")
    return McpUserCredential(value, "") if value else None


def _credential_generation(server_name: str, user_id: str, env_var: str, credential: str | None) -> str | None:
    """Return a fresh opaque generation each time a credential value changes."""
    key = (server_name, user_id, env_var)
    fingerprint = None if credential is None else hmac.new(_CREDENTIAL_SCOPE_KEY, credential.encode("utf-8"), "sha256").hexdigest()
    with _CREDENTIAL_GENERATIONS_LOCK:
        previous = _CREDENTIAL_GENERATIONS.get(key)
        generation = 1 if previous is None else previous[1] + int(previous[0] != fingerprint)
        _CREDENTIAL_GENERATIONS[key] = (fingerprint, generation)
    if credential is None:
        return None
    material = json.dumps([server_name, user_id, env_var, generation], ensure_ascii=True).encode("utf-8")
    return hmac.new(_CREDENTIAL_SCOPE_KEY, material, "sha256").hexdigest()


def user_scoped_stdio_catalog_revision(user_id: str, mcp_plugins: list[str] | None = None) -> str | None:
    """Return a secret-safe revision for the selected user's stdio catalog."""
    if mcp_plugins == []:
        return None
    try:
        config = ExtensionsConfig.from_file()
        servers = config.get_discoverable_mcp_servers()
        if mcp_plugins is not None:
            from deerflow.capabilities.runtime import selected_mcp_server_names

            selected = selected_mcp_server_names(mcp_plugins, config)
            servers = {name: server for name, server in servers.items() if name in selected}
        entries = []
        database_revisions = None
        for name, server in servers.items():
            if not server.uses_user_scoped_stdio_auth:
                continue
            snapshot = server.model_dump(mode="json")
            snapshot["user_auth"]["users"] = {user_id: server.user_auth.users.get(user_id, "")}
            if server.user_auth.credential_source == "database":
                if database_revisions is None:
                    database_revisions = get_mcp_user_credential_store().revisions(user_id)
                snapshot["credential_revision"] = database_revisions.get(name)
            entries.append((name, snapshot))
    except McpCredentialStoreUnavailable:
        # An outage must never reuse a previously successful catalog revision.
        return secrets.token_hex(32)
    except Exception:
        return None
    if not entries:
        return None
    material = json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hmac.new(_CREDENTIAL_SCOPE_KEY, material, "sha256").hexdigest()


async def resolve_stdio_user_connection(
    server_name: str,
    user_id: str,
    base_connection: dict[str, Any],
    env_var: str,
    *,
    current_config: ExtensionsConfig | None = None,
) -> tuple[dict[str, Any], str]:
    """Resolve live owner credentials and an opaque session generation.

    Personal callers supply their freshly loaded owner configuration. Deployment
    callers reload the shared file off the event loop on every invocation.
    """
    if current_config is None:
        try:
            current_config = await asyncio.to_thread(ExtensionsConfig.from_file)
        except Exception:
            raise ToolException("The MCP credential configuration could not be reloaded; retry after the operator fixes it") from None
    server = current_config.mcp_servers.get(server_name)
    auth = server.user_auth if server is not None else None
    if server is None or not server.enabled or server.type != "stdio" or auth is None or not auth.enabled or auth.env_var != env_var:
        raise ToolException("This MCP server credential configuration changed; start a new run")
    try:
        resolved = await asyncio.to_thread(resolve_user_credential, server_name, user_id, auth)
    except McpCredentialStoreUnavailable:
        raise ToolException("MCP credential storage is unavailable. Try again later.") from None
    credential = resolved.value if resolved else ""
    generation = _credential_generation(server_name, user_id, env_var, credential or None)
    if not credential:
        raise ToolException(f"No credential is configured for your account on MCP server '{server_name}'.")
    connection = without_env_var(build_server_params(server_name, server), env_var)
    if normalized_connection_fingerprint(connection) != normalized_connection_fingerprint(base_connection):
        raise ToolException("This MCP server configuration changed; start a new run")
    connection["env"][env_var] = credential
    # Track changes without retaining credentials. The counter makes rolling a
    # credential back to an earlier value produce a new session generation.
    assert generation is not None
    if resolved and resolved.revision:
        generation = hmac.new(_CREDENTIAL_SCOPE_KEY, f"{generation}:{resolved.revision}".encode(), "sha256").hexdigest()
    return connection, generation


def _current_runtime() -> Any | None:
    """Best-effort access to the LangGraph runtime for the current tool call.

    ``get_runtime()`` raises outside a runtime context (embedded clients, unit
    tests, discovery paths); ``resolve_runtime_user_id`` accepts ``None`` and
    falls back to LangGraph auth config and the request-scoped user
    ContextVar, so failures here reduce accuracy but never crash the call.
    """
    try:
        from langgraph.runtime import get_runtime

        return get_runtime()
    except Exception:
        return None


def build_user_scoped_auth_interceptor(extensions_config: ExtensionsConfig) -> Any | None:
    """Build a tool interceptor injecting per-user credentials, or ``None``.

    Returns ``None`` when no enabled HTTP/SSE server declares an enabled ``user_auth``
    block, so callers can skip registration entirely (mirrors
    ``build_oauth_tool_interceptor``).
    """
    user_auth_by_server: dict[str, McpUserScopedAuthConfig] = {}
    urls_by_server: dict[str, str | None] = {}
    # The server's static header spellings, so a configured ``header`` that
    # differs from the static one only in case still *replaces* it at the
    # adapter's case-sensitive connection merge (see ``mcp/headers.py``).
    spellings_by_server: dict[str, dict[str, str]] = {}
    for server_name, server_config in extensions_config.get_enabled_mcp_servers().items():
        if server_config.user_auth is None or not server_config.user_auth.enabled:
            continue
        if server_config.type not in ("sse", "http"):
            # Stdio credentials are injected by the pooled-session wrapper,
            # rather than through HTTP request metadata.
            continue
        user_auth_by_server[server_name] = server_config.user_auth
        urls_by_server[server_name] = server_config.url
        spellings_by_server[server_name] = header_spellings(server_config.headers)

    if not user_auth_by_server:
        return None

    async def user_scoped_auth_interceptor(request: Any, handler: Any) -> Any:
        user_auth = user_auth_by_server.get(request.server_name)
        if user_auth is None:
            return await handler(request)

        # Prefer the runtime attached to the request (set by the adapter when
        # the call originates inside a graph); fall back to the ambient
        # LangGraph runtime, then to resolve_runtime_user_id's own chain
        # (LangGraph auth config → request-scoped user ContextVar → default).
        runtime = getattr(request, "runtime", None)
        if runtime is None:
            runtime = _current_runtime()
        user_id = resolve_runtime_user_id(runtime)
        # Empty string covers a `$ENV_VAR` reference whose variable was unset:
        # ExtensionsConfig.resolve_env_variables stores "" for those, and an
        # empty credential must fail closed rather than send an empty header.
        if user_auth.credential_source == "database":
            try:
                live = await asyncio.to_thread(ExtensionsConfig.from_file)
            except Exception:
                raise ToolException("The MCP credential configuration is unavailable. Try again later.") from None
            server = live.get_enabled_mcp_servers().get(request.server_name)
            if server is None or server.type not in ("http", "sse") or server.user_auth != user_auth or server.url != urls_by_server[request.server_name]:
                raise ToolException("This MCP server credential configuration changed; start a new run")
        try:
            resolved = await asyncio.to_thread(resolve_user_credential, request.server_name, user_id, user_auth)
        except McpCredentialStoreUnavailable:
            raise ToolException("MCP credential storage is unavailable. Try again later.") from None
        credential = resolved.value if resolved else ""
        if not credential:
            if user_auth.on_missing == "passthrough":
                return await handler(request)
            logger.warning(
                "Denied MCP tool call to server '%s': no user-scoped credential for user '%s'",
                request.server_name,
                user_id,
            )
            # The resolved id is included so the operator can copy the exact
            # ``users`` key: it differs by deployment path (a safe-slug like
            # ``alice-example-com-ab12cd34`` via LangGraph auth, a raw user
            # UUID via the embedded Gateway). It is the caller's own id, so
            # surfacing it leaks nothing across users.
            raise ToolException(
                f"No credential is configured for your account (user id '{user_id}') on MCP server '{request.server_name}'. "
                "Configure your credential using the user credential API when database storage is enabled, or ask the operator to update user_auth.users."
            )

        # A credential the transport would refuse (trailing newline from a
        # token file or a CRLF env-file, non-ASCII) must be rejected here. On
        # the line break and whitespace cases h11 renders the full value into
        # its exception message, which ToolErrorHandlingMiddleware copies into
        # a model-visible ToolMessage. Always denied, regardless of on_missing
        # — the user *is* mapped, so falling back to the discovery credential
        # would silently run the call under the shared authority.
        reason = illegal_header_value_reason(credential)
        if reason is not None:
            logger.warning(
                "Denied MCP tool call to server '%s': the user_auth credential for user '%s' cannot be sent as an HTTP header value (%s)",
                request.server_name,
                user_id,
                reason,
            )
            raise ToolException(
                f"The credential configured for your account (user id '{user_id}') on MCP server '{request.server_name}' {reason}, so it cannot be sent as an HTTP header. "
                "Ask the operator to fix that server's user_auth.users entry; a stray newline in the value or its environment variable is the usual cause."
            )

        updated_headers = apply_header_overrides(
            request.headers,
            {user_auth.header: credential},
            spellings=spellings_by_server.get(request.server_name),
        )
        return await handler(request.override(headers=updated_headers))

    return user_scoped_auth_interceptor
