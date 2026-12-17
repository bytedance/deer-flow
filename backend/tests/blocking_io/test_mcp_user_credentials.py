"""SQL, cipher and configuration work stays off the event loop."""

import asyncio
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi import FastAPI
from langchain_mcp_adapters.interceptors import MCPToolCallRequest
from sqlalchemy.orm import sessionmaker

from app.gateway.routers import mcp_user_credentials as routes
from deerflow.config.credentials_key import CredentialsCipher
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp import credential_store
from deerflow.mcp.client import build_server_params, without_env_var
from deerflow.mcp.tools import get_user_scoped_stdio_mcp_tools
from deerflow.mcp.user_scoped_auth import build_user_scoped_auth_interceptor, resolve_stdio_user_connection, user_scoped_stdio_catalog_revision
from deerflow.persistence.mcp_user_credentials import McpUserCredentialRow, SqlMcpUserCredentialRepository


@pytest.mark.asyncio
async def test_api_discovery_and_runtime_sql_and_cipher_use_workers(tmp_path, monkeypatch):
    loop_thread = threading.get_ident()
    observed = []

    def setup():
        engine = sa.create_engine(f"sqlite:///{(tmp_path / 'credentials.db').as_posix()}")
        McpUserCredentialRow.__table__.create(engine)
        repo = SqlMcpUserCredentialRepository(sessionmaker(engine))
        return engine, repo, CredentialsCipher.from_keys([Fernet.generate_key()])

    engine, repo, cipher = await asyncio.to_thread(setup)
    store = credential_store.McpUserCredentialStore(repo, cipher=cipher)
    monkeypatch.setattr(credential_store, "_store", store)

    def guard(target, name):
        original = getattr(target, name)

        def checked(*args, **kwargs):
            observed.append((name, threading.get_ident()))
            assert threading.get_ident() != loop_thread
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, checked)

    for target, names in [(repo, ["get", "write", "revisions"]), (cipher, ["encrypt_text", "decrypt_text"])]:
        for name in names:
            guard(target, name)
    path = tmp_path / "extensions.json"
    await asyncio.to_thread(
        path.write_text,
        json.dumps(
            {
                "mcpServers": {
                    "shared": {"command": "python", "user_auth": {"credential_source": "database", "env_var": "SERVICE_TOKEN"}},
                    "remote": {"type": "http", "url": "https://mcp.example.invalid", "user_auth": {"credential_source": "database"}},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    config = await asyncio.to_thread(ExtensionsConfig.from_file)
    app = FastAPI()
    app.include_router(routes.router)

    async def owner():
        return "alice"

    app.dependency_overrides[routes._owner] = owner
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for server in ["shared", "remote"]:
                assert (await client.put(f"/api/mcp/user-credentials/{server}", json={"credential": "private"})).status_code == 204
            assert all(item["configured"] for item in (await client.get("/api/mcp/user-credentials")).json()["credentials"])
            base = without_env_var(build_server_params("shared", config.mcp_servers["shared"]), "SERVICE_TOKEN")
            connection, _generation = await resolve_stdio_user_connection("shared", "alice", base, "SERVICE_TOKEN")
            assert connection["env"]["SERVICE_TOKEN"] == "private"
            request = MCPToolCallRequest(name="act", args={}, server_name="remote", runtime=SimpleNamespace(context={"user_id": "alice"}, server_info=None))

            async def handler(request):
                return request.headers

            assert (await build_user_scoped_auth_interceptor(config)(request, handler))["Authorization"] == "private"
            # Missing credentials exercise discovery's SQL lookup without launching a process.
            assert await get_user_scoped_stdio_mcp_tools(config, "bob", {"shared"}) == []
            assert await asyncio.to_thread(user_scoped_stdio_catalog_revision, "alice")
            assert (await client.delete("/api/mcp/user-credentials/shared")).status_code == 204
        assert {name for name, _thread in observed} == {"get", "write", "revisions", "encrypt_text", "decrypt_text"}
        assert all(thread != loop_thread for _name, thread in observed)
    finally:
        await asyncio.to_thread(engine.dispose)
