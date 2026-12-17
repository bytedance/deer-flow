"""Install the shared MCP user credential store for the Gateway lifetime."""

import asyncio
from contextlib import asynccontextmanager

from deerflow.config.app_config import AppConfig
from deerflow.mcp.credential_store import McpUserCredentialStore, set_mcp_user_credential_store


def build_mcp_user_credential_store(config: AppConfig) -> McpUserCredentialStore | None:
    database = getattr(config, "database", None)
    if getattr(database, "backend", None) not in ("sqlite", "postgres"):
        return None
    from deerflow.persistence.agents.sql import get_sync_sessionmaker
    from deerflow.persistence.mcp_user_credentials import SqlMcpUserCredentialRepository

    return McpUserCredentialStore(SqlMcpUserCredentialRepository(get_sync_sessionmaker(database.app_sync_sqlalchemy_url)))


@asynccontextmanager
async def mcp_user_credential_persistence(config: AppConfig):
    store = await asyncio.to_thread(build_mcp_user_credential_store, config)
    previous = set_mcp_user_credential_store(store)
    try:
        yield
    finally:
        set_mcp_user_credential_store(previous)
