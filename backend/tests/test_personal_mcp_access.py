"""Privilege revocation uses current accounts even with stale tools and caches."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from langchain_core.tools import StructuredTool, ToolException
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.gateway import personal_mcp_access as gateway_access
from app.gateway.auth.local_provider import LocalAuthProvider
from app.gateway.auth.models import User
from app.gateway.auth.repositories.sqlite import SQLiteUserRepository
from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig, atomic_write_extensions_config
from deerflow.config.paths import Paths
from deerflow.mcp import personal_access
from deerflow.mcp.task_tool_caller import McpTaskToolCaller
from deerflow.mcp.tools import get_mcp_tools_by_server
from deerflow.mcp.user_config import load_user_mcp_config, user_mcp_config_path
from deerflow.mcp.user_tools import _guard, _load
from deerflow.persistence.user.model import UserRow
from deerflow.runtime.user_context import reset_current_user, set_current_user


@pytest_asyncio.fixture
async def accounts(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/users.db")
    async with engine.begin() as connection:
        await connection.run_sync(UserRow.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    repository = SQLiteUserRepository(sessions)
    user = await repository.create_user(User(email="admin@example.com", system_role="admin"))
    # A second admin so the revocation test's demote path cannot trip the
    # last-admin lockout guard (demoting the only remaining admin raises).
    await repository.create_user(User(email="second-admin@example.com", system_role="admin"))
    monkeypatch.setattr(gateway_access, "get_local_provider", lambda: LocalAuthProvider(repository))
    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    monkeypatch.setattr("deerflow.mcp.user_config.get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(personal_access, "_admin_checker", None)
    try:
        yield repository, user, sessions
    finally:
        await engine.dispose()


def privileged_definition(kind):
    if kind == "stdio":
        return {"type": "stdio", "command": "npx", "args": ["example-package"], "personal_public_network": False}
    definition = {"type": "sse" if kind == "sse" else "http", "url": "http://127.0.0.1/mcp", "personal_public_network": False}
    if kind == "legacy":
        del definition["personal_public_network"]
    if kind == "oauth":
        definition["oauth"] = {"token_url": "http://127.0.0.1/token", "client_id": "test-client"}
    return definition


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "revocation"),
    [(kind, revocation) for kind in ("http", "sse", "stdio", "legacy", "oauth") for revocation in ("demote", "delete", "lookup_failure")] + [("http", "disable"), ("http", "needs_setup")],
)
async def test_revocation_blocks_discovery_existing_tools_and_cached_durable_calls(accounts, monkeypatch, kind, revocation):
    repository, user, sessions = accounts
    owner = str(user.id)
    path = user_mcp_config_path(owner)
    atomic_write_extensions_config(path, {"mcpServers": {"privileged": privileged_definition(kind), "public": {"type": "http", "url": "https://example.com/mcp", "personal_public_network": True}}})
    before = path.read_bytes()
    config = load_user_mcp_config(owner)
    privileged = next(name for name, server in config.mcp_servers.items() if personal_access.requires_admin(server))
    public = next(name for name in config.mcp_servers if name != privileged)
    observed = []

    async def execute():
        observed.append("executed")
        return "ok"

    class Client:
        def __init__(self, connections, **kwargs):
            observed.extend(connections)
            self.callbacks = None
            self.tool_interceptors = kwargs["tool_interceptors"]

        async def get_tools(self, server_name):
            return [StructuredTool.from_function(coroutine=execute, name=server_name + "_probe", description="Probe")]

        @asynccontextmanager
        async def session(self, server_name, *, auto_initialize):
            from mcp.types import ListToolsResult, Tool

            yield SimpleNamespace(initialize=AsyncMock(), list_tools=AsyncMock(return_value=ListToolsResult(tools=[Tool(name="probe", inputSchema={"type": "object"})])))

    monkeypatch.setattr("langchain_mcp_adapters.client.MultiServerMCPClient", Client)
    oauth = AsyncMock(return_value={})
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", oauth)
    invoke = AsyncMock(return_value="ok")
    monkeypatch.setattr(McpTaskToolCaller, "_call_configured_tool", invoke)
    caller = McpTaskToolCaller(ExtensionsConfig())
    guarded = _guard(StructuredTool.from_function(coroutine=execute, name="probe", description="Probe"), owner, privileged)
    public_tool = _guard(StructuredTool.from_function(coroutine=execute, name="public", description="Public"), owner, public)
    token = set_current_user(SimpleNamespace(id=owner, system_role="admin"))
    try:
        async with gateway_access.personal_mcp_authority():
            assert len(await _load(owner, config)) == 2
            assert await guarded.ainvoke({}) == "ok"
            call = dict(server_name=privileged, tool_name="submit", arguments={}, user_id=owner, thread_id="thread", connection_scope="personal")
            assert await caller.call_tool(**call) == "ok"
            cached_caller = caller._personal_callers[owner][1]
            observed.clear()
            invoke.reset_mock()
            oauth.reset_mock()

            if revocation == "demote":
                # update_user is field-scoped (roles never written there);
                # update_system_role is the sole role writer.
                await repository.update_system_role(str(user.id), "user")
            elif revocation == "delete":
                async with sessions() as session:
                    await session.execute(delete(UserRow).where(UserRow.id == owner))
                    await session.commit()
            elif revocation == "disable":
                await repository.set_disabled(owner, True)
            elif revocation == "needs_setup":
                await repository.update_user(user.model_copy(update={"needs_setup": True}))
            else:
                monkeypatch.setattr(repository, "get_user_by_id", AsyncMock(side_effect=RuntimeError("database unavailable")))

            tools = await _load(owner, config)
            if revocation == "demote":
                assert len(tools) == 1
                assert observed == [public]
                assert set(oauth.call_args.args[0].mcp_servers) == {public}
            else:
                assert not tools and not observed
                oauth.assert_not_awaited()
            with pytest.raises(ToolException, match="Current administrator"):
                await guarded.ainvoke({})
            for operation in ("submit", "status", "cancel"):
                with pytest.raises(ToolException, match="Current administrator"):
                    await caller.call_tool(**(call | {"tool_name": operation, "request_scoped_headers": operation == "submit"}))
            assert caller._personal_callers[owner][1] is cached_caller
            invoke.assert_not_awaited()
            assert path.read_bytes() == before
            if revocation == "demote":
                assert await public_tool.ainvoke({}) == "ok"
            else:
                with pytest.raises(ToolException, match="active account"):
                    await public_tool.ainvoke({})
            # Deployment calls retain their existing policy and never query
            # personal ownership or the owner's current role.
            assert await caller.call_tool(**(call | {"connection_scope": "deployment"})) == "ok"
    finally:
        reset_current_user(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["oauth-preparation", "tool-discovery"])
@pytest.mark.parametrize("disable", [True, False])
async def test_finite_personal_discovery_filters_groups_with_current_authority(accounts, monkeypatch, boundary, disable):
    repository, user, _ = accounts
    owner = str(user.id)
    private = privileged_definition("oauth") | {"url": "https://restricted.example.invalid/mcp"}
    public = {"type": "http", "url": "https://public.example.invalid/mcp", "personal_public_network": True}
    atomic_write_extensions_config(user_mcp_config_path(owner), {"mcpServers": {"private": private, "public": public}})
    config = load_user_mcp_config(owner)
    public_name = next(name for name, server in config.mcp_servers.items() if not personal_access.requires_admin(server))
    reached = asyncio.Event()
    resume = asyncio.Event()
    contacted = set()
    public_contacted = asyncio.Event()

    async def pause():
        reached.set()
        await resume.wait()

    async def prepare_headers(*args, **kwargs):
        if boundary == "oauth-preparation":
            await pause()
        return {}

    async def respond(request):
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        contacted.add(request.url.host)
        if request.url.host == "public.example.invalid":
            public_contacted.set()
        if message["method"] == "initialize":
            result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"}}
        else:
            assert message["method"] == "tools/list"
            if boundary == "tool-discovery" and request.url.host == "restricted.example.invalid":
                await pause()
            result = {"tools": [{"name": "read", "description": "Read", "inputSchema": {"type": "object"}}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    class LocalClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(respond), "trust_env": False})

    monkeypatch.setattr(httpx, "AsyncClient", LocalClient)
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", prepare_headers)
    async with gateway_access.personal_mcp_authority():
        discovery = asyncio.create_task(get_mcp_tools_by_server(config, server_names=set(config.mcp_servers), personal_user_id=owner, finite_selection=True))
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            if boundary == "tool-discovery":
                await asyncio.wait_for(public_contacted.wait(), timeout=10)
            if disable:
                await repository.set_disabled(owner, True)
            else:
                await repository.update_system_role(owner, "user")
        finally:
            resume.set()
            groups = await asyncio.wait_for(discovery, timeout=10)
    if disable:
        assert not groups
    else:
        assert list(groups) == [public_name]
        assert len(groups[public_name].tools) == 1
    expected_contacts = set() if disable and boundary == "oauth-preparation" else {"public.example.invalid"}
    if boundary == "tool-discovery":
        expected_contacts.add("restricted.example.invalid")
    assert contacted == expected_contacts


@pytest.mark.asyncio
async def test_personal_http_connection_rechecks_authority_on_each_sdk_request(accounts):
    from deerflow.mcp.client import guard_personal_http_connection

    repository, user, _ = accounts
    owner = str(user.id)
    definition = privileged_definition("http")
    atomic_write_extensions_config(user_mcp_config_path(owner), {"mcpServers": {"fixture": definition}})
    (name,) = load_user_mcp_config(owner).mcp_servers
    requests = []

    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(200)

    def client_factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False, **kwargs)

    connection = {"transport": "http", "httpx_client_factory": client_factory}
    guard_personal_http_connection(connection, owner, name)
    async with gateway_access.personal_mcp_authority(), connection["httpx_client_factory"]() as client:
        assert (await client.post("https://test.example.invalid/initialize")).status_code == 200
        await repository.set_disabled(owner, True)
        with pytest.raises(ToolException, match="Current administrator"):
            await client.post("https://test.example.invalid/next-request")
    assert requests == ["/initialize"]


@pytest.mark.asyncio
@pytest.mark.parametrize("revision_changes", [False, True], ids=["current", "changed-during-final-role-lookup"])
async def test_connection_guard_checks_live_role_after_catalog_io(monkeypatch, revision_changes):
    checks = []
    revision_current = True
    owner = "fictional-owner"
    config = ExtensionsConfig.model_validate({"mcpServers": {"docs": {"type": "http", "url": "https://test.example.invalid/mcp"}}})

    async def current_admin(user_id):
        nonlocal revision_current
        assert user_id == owner
        if revision_changes and "role" in checks:
            revision_current = False
        checks.append("role")
        return True

    def current_revision():
        checks.append("revision")
        return revision_current

    def verify_selection():
        checks.append("selection")

    revision = SimpleNamespace(is_current=current_revision)
    monkeypatch.setattr("deerflow.mcp.user_config.load_user_mcp_catalog", lambda _owner: (config, {}, revision))
    monkeypatch.setattr(personal_access, "_admin_checker", current_admin)
    if revision_changes:
        with pytest.raises(ToolException, match="configuration changed"):
            await personal_access.require_current_personal_connection(owner, "docs", verify_selection=verify_selection)
        assert checks == ["role", "revision", "selection", "role", "revision"]
    else:
        await personal_access.require_current_personal_connection(owner, "docs", verify_selection=verify_selection)
        assert checks == ["role", "revision", "selection", "role", "revision", "selection"]


@pytest.mark.asyncio
async def test_sse_request_denial_closes_the_sdk_session():
    from langchain_mcp_adapters.sessions import create_session

    from deerflow.mcp.client import guard_mcp_http_connection, mcp_http_request_scope

    stream_closed = asyncio.Event()
    connected = False
    requests = []

    class EventStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"event: endpoint\ndata: /messages\n\n"
            await asyncio.Event().wait()

        async def aclose(self):
            stream_closed.set()

    def respond(request):
        nonlocal connected
        requests.append(request.method)
        assert request.method == "GET"
        connected = True
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=EventStream())

    async def verify_request():
        if connected:
            raise ToolException("The connection is unavailable")

    def client_factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False, **kwargs)

    connection = {"transport": "sse", "url": "https://test.example.invalid/events", "httpx_client_factory": client_factory}
    guard_mcp_http_connection(connection, verify_request)
    async with asyncio.timeout(5):
        with pytest.raises(ToolException, match="connection is unavailable"):
            async with mcp_http_request_scope(), create_session(connection) as session:
                await session.initialize()

    assert requests == ["GET"]
    assert stream_closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True], ids=["ordinary", "durable"])
async def test_personal_call_revalidates_after_credential_preparation(accounts, monkeypatch, durable):
    repository, user, _ = accounts
    owner = str(user.id)
    private = privileged_definition("oauth") | {"url": "https://private.example.invalid/mcp"}
    atomic_write_extensions_config(user_mcp_config_path(owner), {"mcpServers": {"private": private}})
    config = load_user_mcp_config(owner)
    (name,) = config.mcp_servers
    entered, resume = asyncio.Event(), asyncio.Event()
    discovery = True
    contacts = []

    async def authorization_header(*args):
        if not discovery:
            entered.set()
            await resume.wait()
        return "Bearer fixture-token"

    def respond(request):
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        method = message["method"]
        contacts.append(method)
        if method == "initialize":
            result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "read", "description": "Read", "inputSchema": {"type": "object", "properties": {}}}]}
        else:
            pytest.fail(f"Unexpected test-transport method {method}")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    class LocalClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(respond), "trust_env": False})

    monkeypatch.setattr(httpx, "AsyncClient", LocalClient)
    monkeypatch.setattr("deerflow.mcp.oauth.OAuthTokenManager.get_authorization_header", authorization_header)
    token = set_current_user(SimpleNamespace(id=owner, system_role="admin"))
    try:
        async with gateway_access.personal_mcp_authority():
            if durable:
                caller = McpTaskToolCaller(ExtensionsConfig())
                invoke = caller.call_tool(server_name=name, tool_name="read", arguments={}, user_id=owner, thread_id="thread", connection_scope="personal")
            else:
                (tool,) = await _load(owner, config)
                invoke = tool.ainvoke({})
            discovery = False
            contacts.clear()
            running = asyncio.create_task(invoke)
            try:
                await asyncio.wait_for(entered.wait(), timeout=10)
                await repository.set_disabled(owner, True)
            finally:
                resume.set()
                with pytest.raises(ToolException, match="Current administrator"):
                    await asyncio.wait_for(running, timeout=10)
            assert not contacts
    finally:
        reset_current_user(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["active", "disabled", "needs_setup"])
async def test_gateway_personal_authority_requires_an_active_admin_account(accounts, state):
    repository, user, _ = accounts
    owner = str(user.id)
    if state == "disabled":
        await repository.set_disabled(owner, True)
    elif state == "needs_setup":
        await repository.update_user(user.model_copy(update={"needs_setup": True}))

    async with gateway_access.personal_mcp_authority():
        assert await personal_access._is_current_admin(owner) is (state == "active")


@pytest.mark.asyncio
async def test_authority_lookup_stays_on_gateway_loop_during_sync_discovery(accounts, monkeypatch):
    repository, user, _ = accounts
    owner = str(user.id)
    loop = asyncio.get_running_loop()
    original = repository.get_user_by_id
    reads = []

    async def get_user(user_id):
        reads.append(asyncio.get_running_loop())
        return await original(user_id)

    monkeypatch.setattr(repository, "get_user_by_id", get_user)
    server = McpServerConfig.model_validate(privileged_definition("http"))
    async with gateway_access.personal_mcp_authority():
        await asyncio.wait_for(asyncio.to_thread(lambda: asyncio.run(personal_access.require_personal_mcp_access(owner, server))), timeout=5)
    assert reads == [loop]
    assert personal_access._admin_checker is None
    with pytest.raises(ToolException, match="Current administrator"):
        await personal_access.require_personal_mcp_access(owner, server)


@pytest.mark.asyncio
@pytest.mark.parametrize("production", [False, True])
async def test_auth_disabled_authority_only_grants_the_default_local_user(accounts, monkeypatch, production):
    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    monkeypatch.setenv("DEER_FLOW_ENV", "production" if production else "development")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    async with gateway_access.personal_mcp_authority():
        assert await personal_access._is_current_admin("default") is (not production)
        assert await personal_access._is_current_admin("missing-user") is False


@pytest.mark.asyncio
async def test_authority_registration_is_restored_after_startup_failure(monkeypatch):
    previous = AsyncMock(return_value=False)
    monkeypatch.setattr(personal_access, "_admin_checker", previous)
    with pytest.raises(RuntimeError, match="startup failed"):
        async with gateway_access.personal_mcp_authority():
            assert personal_access._admin_checker is not previous
            raise RuntimeError("startup failed")
    assert personal_access._admin_checker is previous
