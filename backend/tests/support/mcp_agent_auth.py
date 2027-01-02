"""Offline OAuth/MCP endpoints and isolated operator policy for auth tests."""

import asyncio
import atexit
import importlib.util
import json
import sys
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from deerflow.config.agents_config import AgentConfig
from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
from deerflow.subagents import capacity as subagent_capacity


@pytest.fixture
def real_subagents(monkeypatch):
    # conftest stubs this module to break collection-time import cycles.
    # Restore production execution, including its persistent loop and registry.
    path = Path(__file__).parents[2] / "packages/harness/deerflow/subagents/executor.py"
    spec = importlib.util.spec_from_file_location("_mcp_auth_executor", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    for name in ("deerflow.tools.builtins.task_tool", "deerflow.subagents.batch_service"):
        target = importlib.import_module(name)
        for attribute in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "force_cleanup_background_task", "get_background_task_result", "request_cancel_background_task", "run_on_isolated_subagent_loop"):
            monkeypatch.setattr(target, attribute, getattr(module, attribute))
    yield module
    # A child gives its capacity slot back after its parent has already returned.
    # Stopping the loop before that leaves the process-wide capacity busy, and
    # every later test that runs a real subagent fails.
    loop, controller = module._isolated_subagent_loop, subagent_capacity._controller
    owned = loop is not None and subagent_capacity._controller_loop is loop
    deadline = time.monotonic() + 10
    while owned and controller.snapshot().running and time.monotonic() < deadline:
        time.sleep(0.01)
    leaked = controller.snapshot().running if owned else 0
    atexit.unregister(module._shutdown_isolated_subagent_loop)
    module._shutdown_isolated_subagent_loop()
    assert not leaked, "A subagent still held a capacity slot when its event loop stopped"


@pytest.fixture
def child_scope_tool(monkeypatch):
    """Observe the final tool invocation independently of model binding."""
    from langchain_core.tools import tool
    from langgraph.runtime import get_runtime

    from deerflow.config.tool_config import ToolConfig
    from deerflow.runtime.user_context import get_authenticated_user_id, get_current_user, get_effective_user_id, resolve_runtime_owner

    calls = []

    @tool
    async def observe_scope() -> str:
        """Record this child tool's execution context."""
        calls.append((resolve_runtime_owner(get_runtime()), get_effective_user_id(), get_authenticated_user_id(), get_current_user()))
        return "recorded"

    monkeypatch.setattr(sys.modules[__name__], "observe_scope", observe_scope, raising=False)
    config = ToolConfig(name="observe_scope", group="fixture", use=f"{__name__}:observe_scope")
    return config, calls


class AgentAuthModel(BaseChatModel):
    """A configured model boundary for the real Gateway subprocess test."""

    @property
    def _llm_type(self):
        return "offline-agent-auth"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        answer = AIMessage(content="done")
        if not any(isinstance(message, ToolMessage) for message in messages):
            answer = AIMessage(content="", tool_calls=[{"name": "tickets_submit_job", "args": {}, "id": "submit-1", "type": "tool_call"}])
        return ChatResult(generations=[ChatGeneration(message=answer)])


@pytest.fixture
def agent_auth_env(tmp_path, monkeypatch):
    from deerflow.mcp import agent_auth
    from deerflow.mcp.agent_auth import agent_definition_digest

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    monkeypatch.setattr(agent_auth, "_token_managers", OrderedDict())
    agent = AgentConfig(name="research-bot", tool_groups=["mcp"], skills=[])
    soul = "Research only."
    directory = tmp_path / "users" / "alice" / "agents" / agent.name
    directory.mkdir(parents=True)
    (directory / "config.yaml").write_text(json.dumps(agent.model_dump(mode="json")), encoding="utf-8")
    (directory / "SOUL.md").write_text(soul, encoding="utf-8")
    config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "extensions": {
                "mcpServers": {
                    "tickets": {
                        "type": "http",
                        "url": "https://mcp.example",
                        "agent_auth": True,
                        "headers": {"authorization": "Bearer discovery-secret"},
                    }
                }
            },
            "mcp_agent_auth": {
                "research-tickets": {
                    "server": "tickets",
                    "agent": agent.name,
                    "owners": ["alice"],
                    "definition_digests": [agent_definition_digest(agent, soul)],
                    "oauth": {
                        "grant_type": "client_credentials",
                        "token_url": "https://idp.example/token",
                        "client_id": "research-client",
                        "client_secret": "private-client-secret",
                    },
                }
            },
        }
    )
    set_app_config(config)
    yield SimpleNamespace(agent=agent, soul=soul, directory=directory, config=config)
    reset_app_config()


@pytest.fixture
def agent_mcp_transport(monkeypatch):
    from urllib.parse import parse_qs

    calls, token_clients, token_forms, discoveries = [], [], [], []
    transport = SimpleNamespace(
        tool_names=("submit_job", "poll_job", "cancel_job", "search"),
        calls=calls,
        call_hosts=[],
        token_clients=token_clients,
        token_forms=token_forms,
        discoveries=discoveries,
        sessions=[],
        polls=[],
        poll_proofs=[],
    )

    class EventStream(httpx.AsyncByteStream):
        def __init__(self):
            self.messages = asyncio.Queue()

        async def __aiter__(self):
            yield b"event: endpoint\ndata: /messages\n\n"
            while True:
                yield b"event: message\ndata: " + await self.messages.get() + b"\n\n"

    def respond(request, events):
        if request.url.path == "/token":
            form = parse_qs(request.content.decode())
            token_forms.append(form)
            client = form["client_id"][0]
            token_clients.append(client)
            return httpx.Response(200, json={"access_token": client + "-token", "expires_in": 3600})
        if request.method == "GET" and request.url.path == "/sse":
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=events)
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        method = message["method"]
        if method == "initialize":
            transport.sessions.append(request.headers.get("authorization"))
            result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "tickets", "version": "1"}}
        elif method == "tools/list":
            discoveries.append(request.headers.get("authorization"))
            result = {"tools": [{"name": name, "description": name, "inputSchema": {"type": "object", "properties": {}}} for name in transport.tool_names]}
        elif method == "tools/call":
            assert len(request.headers.get_list("authorization")) == 1
            name, authorization = message["params"]["name"], request.headers["authorization"]
            calls.append((name, authorization))
            transport.call_hosts.append(request.url.host)
            assert authorization.startswith("Bearer research-client") or authorization == "Bearer discovery-secret"
            remote_id = f"remote-{len(calls)}" if name == "submit_job" else message["params"].get("arguments", {}).get("task_id", "remote-1")
            if name == "poll_job":
                from deerflow.runtime.user_context import get_authenticated_user_id

                transport.poll_proofs.append(get_authenticated_user_id())
                transport.polls.append((message["params"].get("arguments", {}).get("task_id"), authorization))
            result = {"isError": False, "content": [{"type": "text", "text": "ok"}], "structuredContent": {"task_id": remote_id, "status": "cancelled" if name == "cancel_job" else "running"}}
        else:
            raise AssertionError(method)
        response = httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})
        if request.url.path == "/messages":
            events.messages.put_nowait(response.content)
            return httpx.Response(202)
        return response

    original = httpx.AsyncClient

    class OfflineClient(original):
        def __init__(self, *args, **kwargs):
            events = EventStream()
            kwargs.setdefault("transport", httpx.MockTransport(lambda request: respond(request, events)))
            kwargs["trust_env"] = False
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", OfflineClient)
    return transport
