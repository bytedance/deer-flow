"""Host-bound run control: authorization, lifecycle and ordinary admission."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from deerflow_extension_api.agent_runs import AgentRunError, require_agent_runs, resolve_agent_runs
from fastapi import FastAPI, Request

from app.gateway.auth.models import User
from app.gateway.authz import AuthContext
from app.gateway.extension_agent_runs import GatewayAgentRunsHost


async def _expire_grant(workers, task_id):
    """Move a grant's deadline behind the database clock, keeping the host clock honest."""
    from sqlalchemy import update

    from deerflow.persistence.clock import db_now
    from deerflow.persistence.coordination.model import CoordinationGrantRow

    async with workers.repo._sessions.begin() as session:
        await session.execute(update(CoordinationGrantRow).where(CoordinationGrantRow.task_id == task_id).values(expires_at=db_now(session.get_bind().dialect.name) - 1))


@pytest.fixture
def host(monkeypatch):
    user = User(email="alice@example.com")
    app = FastAPI()
    load_user = AsyncMock(return_value=user)
    control = GatewayAgentRunsHost(app, load_user=load_user)
    request = Request({"type": "http", "app": app, "headers": [], "state": {}})
    request.state.user = user
    request.state.auth_source = "session"
    request.state.auth = AuthContext(user, ["threads:write", "threads:read", "runs:create", "runs:read", "runs:cancel"])
    monkeypatch.setattr("app.gateway.extension_agent_runs.resolve_route_permissions", AsyncMock(return_value=list(request.state.auth.permissions)))
    return control, request, load_user


def test_unsupported_host_and_credentials_fail_closed(host):
    control, request, _ = host
    assert resolve_agent_runs(request) is None
    with pytest.raises(NotImplementedError):
        require_agent_runs(request)
    request.state.auth_source = "pat"
    assert control.bind(request) is None
    request.state.auth_source = "internal"
    assert control.bind(request) is None


def test_unstamped_requests_receive_no_delegated_capability(host):
    control, request, _ = host
    assert control.bind(SimpleNamespace(state=SimpleNamespace())) is None
    assert control.bind(SimpleNamespace(state=SimpleNamespace(user=request.state.user, auth_source="internal"))) is None
    request.state.auth = SimpleNamespace(is_authenticated=False)
    assert control.bind(request) is None


def test_binding_rejects_inconsistent_authenticated_identity(host):
    control, request, _ = host
    request.state.user = User(email="other@example.com")
    with pytest.raises(PermissionError):
        control.bind(request)


@pytest.mark.asyncio
async def test_handle_rechecks_user_and_shutdown_before_dispatch(host, monkeypatch):
    control, request, load_user = host
    runs = control.bind(request)
    handler = AsyncMock(return_value=SimpleNamespace(thread_id="thread-a"))
    monkeypatch.setattr("app.gateway.routers.threads.create_thread", handler)
    assert await runs.create_thread() == "thread-a"
    load_user.return_value = request.state.user.model_copy(update={"token_version": 1})
    with pytest.raises(AgentRunError, match="revoked"):
        await runs.create_thread()
    load_user.return_value = request.state.user
    control.close()
    with pytest.raises(AgentRunError, match="unavailable"):
        await runs.create_thread()
    assert handler.await_count == 1


@pytest.mark.asyncio
async def test_handle_rechecks_current_account_disablement(host, monkeypatch):
    control, request, load_user = host
    runs = control.bind(request)
    handler = AsyncMock(return_value=SimpleNamespace(thread_id="thread-a"))
    monkeypatch.setattr("app.gateway.routers.threads.create_thread", handler)
    assert await runs.create_thread() == "thread-a"
    # Disabling the account leaves token_version unchanged, so the per-operation
    # guard must observe the current disabled state, not only the mint-time one.
    load_user.return_value = request.state.user.model_copy(update={"disabled": True})
    with pytest.raises(AgentRunError, match="revoked"):
        await runs.create_thread()
    assert handler.await_count == 1


@pytest.mark.asyncio
async def test_permissions_are_intersected_with_original_grant_and_current_policy(host, monkeypatch):
    control, request, _ = host
    request.state.auth.permissions = ["runs:read"]
    runs = control.bind(request)
    request.state.auth.permissions.append("threads:write")
    monkeypatch.setattr("app.gateway.extension_agent_runs.resolve_route_permissions", AsyncMock(return_value=["threads:write", "runs:read"]))
    with pytest.raises(AgentRunError) as denied:
        await runs.create_thread()
    assert denied.value.status_code == 403
    monkeypatch.setattr("app.gateway.extension_agent_runs.resolve_route_permissions", AsyncMock(return_value=[]))
    with pytest.raises(AgentRunError) as revoked:
        await runs.get(thread_id="thread-a", run_id="run-a")
    assert revoked.value.status_code == 403


def test_runtime_handle_is_host_owned_redacted_and_released():
    from deerflow_extension_api.agent_runs import AGENT_RUNS_CONTEXT_KEY

    from deerflow.runtime.runs.worker import _build_runtime_context, _install_runtime_context, _release_run_scoped_references
    from deerflow.runtime.secret_context import redact_config_secrets

    key = AGENT_RUNS_CONTEXT_KEY
    assert key not in _build_runtime_context("thread", "run", {key: "forged"})
    handle = object()
    runtime = _build_runtime_context("thread", "run", {key: "forged"}, agent_runs=handle)
    config = {"context": {key: "forged"}, "configurable": {key: "forged"}}
    _install_runtime_context(config, runtime)
    assert config["context"][key] is handle
    assert key not in config["configurable"]
    assert key not in redact_config_secrets(config)["context"]
    _release_run_scoped_references([config], runtime, None)
    assert key not in runtime
    assert key not in config["context"]


@pytest_asyncio.fixture
async def runtime(host, monkeypatch, tmp_path):
    import asyncio

    from deerflow_extension_api.agent_runs import AGENT_RUNS_CONTEXT_KEY
    from langchain_core.messages import AIMessage, ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import MessagesState, StateGraph
    from langgraph.runtime import Runtime
    from langgraph.store.memory import InMemoryStore
    from langgraph.types import interrupt

    from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
    from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
    from deerflow.runtime import RunManager
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.store.memory import MemoryRunStore
    from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge

    control, request, _ = host
    state = request.app.state
    state.agent_runs_host = control
    state.checkpointer = InMemorySaver()
    state.store = InMemoryStore()
    state.thread_store = MemoryThreadMetaStore(state.store)
    state.run_store = MemoryRunStore()
    state.run_manager = RunManager(store=state.run_store)
    state.run_event_store = MemoryRunEventStore()
    state.stream_bridge = MemoryStreamBridge()
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    set_app_config(AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}}))
    entered = asyncio.Event()
    handles = []

    async def answer(state: MessagesState, runtime: Runtime):
        handles.append(runtime.context.get(AGENT_RUNS_CONTEXT_KEY))
        prompt = state["messages"][-1].content
        if prompt == "wait":
            entered.set()
            await getattr(request.app.state, "release_worker", asyncio.Event()).wait()
        if present := getattr(request.app.state, "present_worker_report", None):
            await present(prompt, runtime)
        if prompt == "approve":
            prompt = interrupt({"question": "Continue?"})
        if prompt == getattr(request.app.state, "clarify_on", None):
            question = "Which quarter?"
            call = {"name": "ask_clarification", "args": {"question": question}, "id": "quarter"}
            artifact = {"human_input": {"kind": "human_input_request", "request_id": "quarter", "question": question}}
            return {"messages": [AIMessage(content="", tool_calls=[call]), ToolMessage(content=question, tool_call_id="quarter", artifact=artifact)]}
        return {"messages": [AIMessage(content=f"answer:{prompt}")]}

    def factory(*, config):
        if (settings := getattr(state, "observed_worker_settings", None)) is not None and "run_id" in config["context"]:
            context = config["context"]
            settings.append((config["recursion_limit"], context.get("thinking_enabled"), context.get("is_plan_mode")))
        builder = StateGraph(MessagesState)
        builder.add_node("answer", answer)
        builder.set_entry_point("answer")
        builder.set_finish_point("answer")
        from deerflow_extension_api import AgentAssemblyDescriptor

        from deerflow.agents.lead_agent.agent import LeadAgentAssembly

        descriptor = AgentAssemblyDescriptor(
            namespace="fixture",
            agent_name="lead-agent",
            requested_model=None,
            effective_model="fixture-model",
            model_parameters={"temperature": 0},
            thinking_enabled=False,
            reasoning_effort=None,
            base_prompt_hash="fixture-prompt",
            tools=(),
            middlewares=(),
            deferred_tool_names=(),
            enabled_skills=(),
            effective_policies={"skill_catalog_hash": "fixture-skills"},
        )
        return LeadAgentAssembly(graph=builder.compile(), descriptor=descriptor, effective_model="fixture-model")

    monkeypatch.setattr("app.gateway.services.resolve_agent_factory", lambda _: factory)
    try:
        yield control.bind(request), state, request, entered, handles
    finally:
        control.close()
        await state.run_manager.shutdown()
        reset_app_config()


@pytest.mark.asyncio
async def test_real_run_lifecycle_and_automatic_followup(runtime):
    runs, state, request, entered, handles = runtime
    thread_a = await runs.create_thread(thread_id="extension-a")
    first = await runs.start(thread_id=thread_a, input={"messages": [{"role": "user", "content": "first"}]}, idempotency_key="team:first")
    assert (await runs.wait(thread_id=thread_a, run_id=first.run_id, timeout=5)).status == "success"
    retry = await runs.start(thread_id=thread_a, input={"messages": [{"role": "user", "content": "first"}]}, idempotency_key="team:first")
    assert retry.run_id == first.run_id
    output_a = await runs.get_state(thread_id=thread_a)
    assert output_a["values"]["messages"][-1]["content"] == "answer:first"
    assert handles and all(handle is not None for handle in handles)
    # A service holding only the original capability can hand A's result to B.
    thread_b = await runs.create_thread(thread_id="extension-b")
    second = await runs.start(thread_id=thread_b, input={"messages": [{"role": "user", "content": output_a["values"]["messages"][-1]["content"]}]})
    assert (await runs.wait(thread_id=thread_b, run_id=second.run_id, timeout=5)).status == "success"
    continued = await runs.start(thread_id=thread_a, input={"messages": [{"role": "user", "content": "next"}]})
    assert (await runs.wait(thread_id=thread_a, run_id=continued.run_id, timeout=5)).status == "success"
    snapshot = await runs.get_state(thread_id=thread_a)
    assert [message["content"] for message in snapshot["values"]["messages"]] == ["first", "answer:first", "next", "answer:next"]
    stored = await state.thread_store.get(thread_a, user_id=str(request.state.user.id))
    assert stored["user_id"] == str(request.state.user.id)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="Descriptor-confined artifact imports require POSIX")
async def test_team_artifact_import_is_authorized_idempotent_and_confined(runtime):
    import asyncio
    import hashlib

    from deerflow.config.paths import get_paths

    runs, state, request, entered, _ = runtime
    runs = runs.for_plugin("artifact-fixture")
    thread = await runs.create_thread(thread_id="artifact-recipient")
    content = b"%PDF-1.7\n\x00\xff immutable source"
    imported = await runs.import_artifact(thread_id=thread, filename="report.pdf", content=content)
    assert imported["sha256"] == hashlib.sha256(content).hexdigest()
    assert imported["size"] == len(content)
    target = get_paths().sandbox_uploads_dir(thread, user_id=str(request.state.user.id)) / imported["filename"]
    assert await asyncio.to_thread(target.read_bytes) == content
    assert await runs.import_artifact(thread_id=thread, filename="report.pdf", content=content) == imported
    assert len(await asyncio.to_thread(lambda: list(target.parent.iterdir()))) == 1
    await asyncio.to_thread(target.write_bytes, b"recipient edited its copy")
    with pytest.raises(AgentRunError) as changed:
        await runs.import_artifact(thread_id=thread, filename="report.pdf", content=content)
    assert changed.value.status_code == 422
    assert await asyncio.to_thread(target.read_bytes) == b"recipient edited its copy"
    run = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "wait"}]})
    await asyncio.wait_for(entered.wait(), 5)
    with pytest.raises(AgentRunError) as busy:
        await runs.import_artifact(thread_id=thread, filename="other.pdf", content=content)
    assert busy.value.status_code == 409
    with pytest.raises(AgentRunError) as capture_busy:
        await runs.read_artifact(thread_id=thread, path="/mnt/user-data/outputs/report.pdf")
    assert capture_busy.value.status_code == 409
    await runs.cancel(thread_id=thread, run_id=run.run_id)
    await runs.wait(thread_id=thread, run_id=run.run_id, timeout=5)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="Descriptor-confined artifact imports require POSIX")
async def test_team_artifact_import_rechecks_permission_owner_and_payload(runtime, monkeypatch):
    runs, state, request, _, _ = runtime
    thread = await runs.create_thread(thread_id="artifact-recipient")
    runs = runs.for_plugin("artifact-fixture")
    for filename, content in (("../escape.txt", b"x"), ("/etc/passwd", b"x"), ("bad\nname.txt", b"x"), ("report.pdf", b"x" * (2 * 1024 * 1024 + 1))):
        with pytest.raises(AgentRunError) as invalid:
            await runs.import_artifact(thread_id=thread, filename=filename, content=content)
        assert invalid.value.status_code == 422
    with pytest.raises(AgentRunError) as missing:
        await runs.import_artifact(thread_id="unknown-thread", filename="report.txt", content=b"x")
    assert missing.value.status_code == 404
    monkeypatch.setattr("app.gateway.extension_agent_runs.resolve_route_permissions", AsyncMock(return_value=["threads:read"]))
    with pytest.raises(AgentRunError) as denied:
        await runs.import_artifact(thread_id=thread, filename="report.txt", content=b"x")
    assert denied.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("launcher", ["scheduled", "mcp"])
async def test_internal_launchers_work_with_installed_host_without_delegation(runtime, launcher, monkeypatch):
    from app.gateway.services import launch_mcp_task_notification_run, launch_scheduled_thread_run

    runs, state, request, _, handles = runtime
    monkeypatch.setattr("app.gateway.services.get_local_provider", lambda: SimpleNamespace(get_user=AsyncMock(return_value=request.state.user)))
    thread = await runs.create_thread(thread_id="internal-launch")
    kwargs = dict(app=request.app, thread_id=thread, assistant_id="lead_agent", owner_user_id=str(request.state.user.id))
    if launcher == "scheduled":
        result = await launch_scheduled_thread_run(**kwargs, prompt="scheduled", metadata={"scheduled_task_run_id": "occurrence-1"})
    else:
        result = await launch_mcp_task_notification_run(**kwargs, task_id="task-1", dispatch_version=1, dispatch_attempt=1, event={"status": "completed"})
    assert (await runs.wait(thread_id=thread, run_id=result["run_id"], timeout=5)).status == "success"
    assert handles == [None]
    assert (await state.thread_store.get(thread, user_id=str(request.state.user.id)))["user_id"] == str(request.state.user.id)


@pytest.mark.asyncio
async def test_plugin_actions_isolate_same_local_idempotency_key(runtime):
    import json

    from deerflow_extension_api.agent_runs import AGENT_RUNS_RESOLVER_KEY
    from deerflow_extension_api.auth import EXTENSION_PRINCIPAL_RESOLVER_KEY, ExtensionPrincipal
    from deerflow_extension_api.plugins import BackendAction, PluginContribution

    from app.gateway.routers.plugins import invoke_plugin_action
    from deerflow.extensions.registry import ExtensionRegistry

    runs, state, request, _, _ = runtime
    thread = await runs.create_thread(thread_id="plugin-keys")

    async def start(payload, context):
        run = await context.agent_runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "same input"}]}, idempotency_key=payload["key"])
        return {"run_id": run.run_id}

    registry = ExtensionRegistry()
    for namespace in ("community.first", "community.second"):
        with registry.attributed_to(namespace):
            registry.plugin(PluginContribution(namespace=namespace, title=namespace, enabled=True, backend=(BackendAction("start", start),)))
    state.extensions = registry.build()
    setattr(state, AGENT_RUNS_RESOLVER_KEY, state.agent_runs_host.bind)
    setattr(state, EXTENSION_PRINCIPAL_RESOLVER_KEY, lambda _: ExtensionPrincipal(str(request.state.user.id)))

    async def invoke(namespace):
        async def receive():
            return {"type": "http.request", "body": json.dumps({"key": "shared:operation"}).encode(), "more_body": False}

        admitted = Request({"type": "http", "app": request.app, "headers": [], "state": {"user": request.state.user, "auth": request.state.auth, "auth_source": "session"}}, receive)
        return await invoke_plugin_action(admitted, namespace, "start")

    first = await invoke("community.first")
    await runs.wait(thread_id=thread, run_id=first["run_id"], timeout=5)
    second = await invoke("community.second")
    assert second["run_id"] != first["run_id"]
    await runs.wait(thread_id=thread, run_id=second["run_id"], timeout=5)
    assert (await invoke("community.first"))["run_id"] == first["run_id"]


@pytest.mark.asyncio
async def test_plugin_scoping_preserves_key_validation_and_authorization(host):
    control, request, load_user = host
    scoped = control.bind(request).for_plugin("community.test")
    assert scoped.for_plugin("community.test") is scoped
    with pytest.raises(AgentRunError):
        scoped.for_plugin("community.other")
    for key in ("", " ", "x" * 201, 1):
        with pytest.raises(AgentRunError) as invalid:
            await scoped.start(thread_id="thread", input={}, idempotency_key=key)
        assert invalid.value.status_code == 422
    load_user.return_value = None
    with pytest.raises(AgentRunError) as revoked:
        await scoped.get(thread_id="thread", run_id="run")
    assert revoked.value.status_code == 403


@pytest.mark.asyncio
async def test_wait_uses_capped_backoff_and_returns_terminal_status(host, monkeypatch):
    from deerflow_extension_api.agent_runs import AgentRun

    control, request, _ = host
    runs = control.bind(request)
    runs.get = AsyncMock(side_effect=[AgentRun("thread", "run", "running")] * 6 + [AgentRun("thread", "run", "interrupted")])
    sleep = AsyncMock()
    monkeypatch.setattr("app.gateway.extension_agent_runs.asyncio.sleep", sleep)
    assert (await runs.wait(thread_id="thread", run_id="run")).status == "interrupted"
    assert [call.args[0] for call in sleep.await_args_list] == [0.25, 0.5, 1, 2, 4, 4]


@pytest.mark.asyncio
async def test_real_interrupt_resume_conflict_and_cancel(runtime):
    import asyncio

    runs, _, _, entered, _ = runtime
    thread = await runs.create_thread(thread_id="interrupt-test")
    first = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "approve"}]})
    assert (await runs.wait(thread_id=thread, run_id=first.run_id, timeout=5)).status == "waiting_for_input"
    assert (await runs.get_state(thread_id=thread))["next"] == ["answer"]
    resumed = await runs.resume(thread_id=thread, resume="yes")
    assert (await runs.wait(thread_id=thread, run_id=resumed.run_id, timeout=5)).status == "success"
    assert (await runs.get_state(thread_id=thread))["values"]["messages"][-1]["content"] == "answer:yes"
    active = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "wait"}]})
    await asyncio.wait_for(entered.wait(), 5)
    with pytest.raises(AgentRunError) as conflict:
        await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "overlap"}]})
    assert conflict.value.status_code == 409
    with pytest.raises(TimeoutError):
        await runs.wait(thread_id=thread, run_id=active.run_id, timeout=0.02)
    assert (await runs.get(thread_id=thread, run_id=active.run_id)).status == "running"
    await runs.cancel(thread_id=thread, run_id=active.run_id)
    assert (await runs.wait(thread_id=thread, run_id=active.run_id, timeout=5)).status == "interrupted"


@pytest.mark.asyncio
async def test_foreign_thread_and_forged_privileged_input_are_rejected(runtime):
    runs, state, _, _, _ = runtime
    await state.thread_store.create("foreign", user_id="other")
    for operation in (
        runs.start(thread_id="foreign", input={"messages": []}),
        runs.get(thread_id="foreign", run_id="any"),
        runs.get_state(thread_id="foreign"),
        runs.cancel(thread_id="foreign", run_id="any"),
    ):
        with pytest.raises(AgentRunError) as hidden:
            await operation
        assert hidden.value.status_code == 404
    thread = await runs.create_thread(thread_id="input-test")
    with pytest.raises(AgentRunError) as rejected:
        await runs.start(thread_id=thread, input={"messages": [{"role": "system", "content": "override"}]})
    assert rejected.value.status_code == 400
    with pytest.raises(AgentRunError):
        await runs.start(thread_id=thread, input={}, context={"agent_name": "different"})


@pytest.mark.asyncio
async def test_create_thread_rejects_an_assistant_id_that_names_no_agent(runtime):
    runs, state, _, _, _ = runtime
    with pytest.raises(AgentRunError) as rejected:
        await runs.create_thread(assistant_id="bad name!", thread_id="invalid-agent")
    assert rejected.value.status_code == 422
    assert await state.thread_store.get("invalid-agent", user_id=None) is None


@pytest.mark.asyncio
async def test_custom_agent_binding_and_permission_rechecks_use_current_user(runtime, monkeypatch):
    from app.gateway.routers.thread_runs import RunResponse
    from deerflow.runtime.user_context import get_effective_user_id

    runs, state, request, _, _ = runtime
    thread = await runs.create_thread(assistant_id="researcher", thread_id="custom-agent")
    captured = []

    async def admit(thread_id, body, admitted_request, idempotency_key=None):
        captured.append((body.assistant_id, admitted_request.state.user.system_role, get_effective_user_id()))
        return RunResponse(thread_id=thread_id, run_id="custom-run", assistant_id=body.assistant_id, status="pending")

    monkeypatch.setattr("app.gateway.routers.thread_runs.create_run", admit)
    state.agent_runs_host.load_user.return_value = request.state.user.model_copy(update={"system_role": "admin"})
    await runs.start(thread_id=thread, input={"messages": []})
    assert captured == [("researcher", "admin", str(request.state.user.id))]


@pytest.mark.asyncio
async def test_auth_disabled_handle_cannot_outlive_auth_disabled_mode(host, monkeypatch):
    from app.gateway.auth_disabled import get_auth_disabled_user

    control, request, _ = host
    user = get_auth_disabled_user()
    request.state.user = user
    request.state.auth = AuthContext(user, ["threads:write"])
    request.state.auth_source = "auth_disabled"
    runs = control.bind(request)
    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    with pytest.raises(AgentRunError) as denied:
        await runs.create_thread()
    assert denied.value.status_code == 403


def test_action_and_tool_context_keep_positional_compatibility():
    from deerflow_extension_api import ActionContext, ExtensionPrincipal, ToolContext

    principal = ExtensionPrincipal("owner")
    assert ActionContext(principal, {}).agent_runs is None
    assert ToolContext(principal, {}, "thread").agent_runs is None


@pytest.mark.asyncio
async def test_configuration_revision_is_private_scoped_and_detects_changes(host, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    control, request, load_user = host
    app_config = {"models": [{"api_key": "secret", "name": "a"}]}
    agent_config = {"name": "reviewer", "model": "a"}
    soul = Mock(return_value="review carefully")
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: SimpleNamespace(model_dump=lambda **kw: app_config))
    monkeypatch.setattr("deerflow.config.extensions_config.get_extensions_config", lambda: SimpleNamespace(model_dump=lambda **kw: {}))
    monkeypatch.setattr("deerflow.config.agents_config.load_agent_config", lambda *a, **kw: SimpleNamespace(model_dump=lambda **kw: agent_config))
    monkeypatch.setattr("deerflow.config.agents_config.load_agent_soul", soul)
    runs = control.bind(request)
    before = await runs.configuration_revision(assistant_ids=["reviewer", "lead_agent"])
    assert len(before) == 64 and "secret" not in before
    assert before == await runs.configuration_revision(assistant_ids=["lead_agent", "reviewer"])
    soul.return_value = "changed instructions"
    assert before != await runs.configuration_revision(assistant_ids=["reviewer", "lead_agent"])
    soul.return_value = "review carefully"
    agent_config["model"] = "b"
    assert before != await runs.configuration_revision(assistant_ids=["reviewer", "lead_agent"])
    load_user.return_value = None
    with pytest.raises(AgentRunError, match="revoked"):
        await runs.configuration_revision(assistant_ids=["lead_agent"])


@pytest.mark.asyncio
async def test_actual_assembly_evidence_is_retained_and_bound(runtime):
    runs, state, request, _, _ = runtime
    thread = await runs.create_thread(thread_id="proof-thread")
    run = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "proof"}]})
    assert (await runs.wait(thread_id=thread, run_id=run.run_id, timeout=5)).status == "success"
    evidence = await runs.configuration_evidence(thread_id=thread, run_id=run.run_id)
    assert evidence["model"] == "fixture-model"
    assert evidence["run_id"] == run.run_id
    evidence["model"] = "tampered"
    retained = await runs.configuration_evidence(thread_id=thread, run_id=run.run_id)
    assert retained["model"] == "fixture-model"
    with pytest.raises(ValueError, match="immutable"):
        await state.run_manager.record_assembly_evidence(run.run_id, evidence)
    other = await runs.create_thread(thread_id="other-proof-thread")
    with pytest.raises(AgentRunError):
        await runs.configuration_evidence(thread_id=other, run_id=run.run_id)


@pytest.mark.asyncio
async def test_evidence_persistence_failure_prevents_execution(runtime, monkeypatch):
    runs, state, _, _, handles = runtime

    async def fail(*args, **kwargs):
        raise RuntimeError("evidence persistence unavailable")

    monkeypatch.setattr(state.run_manager, "record_assembly_evidence", fail)
    thread = await runs.create_thread(thread_id="proof-failure")
    run = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "must not run"}]})
    assert (await runs.wait(thread_id=thread, run_id=run.run_id, timeout=5)).status == "error"
    assert not handles
    with pytest.raises(AgentRunError, match="unavailable"):
        await runs.configuration_evidence(thread_id=thread, run_id=run.run_id)


@pytest.mark.asyncio
async def test_peer_takeover_during_assembly_is_not_undone_by_evidence(runtime, monkeypatch, tmp_path):
    """A peer reclaims the run while this worker assembles; evidence must not revive the row."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update
    from test_run_repository import _cleanup, _make_repo

    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.persistence.run.model import RunRow
    from deerflow.runtime import RunManager
    from deerflow.runtime.assembly_evidence import EVIDENCE_KEY

    runs, state, _, _, handles = runtime
    repository = await _make_repo(tmp_path)
    state.run_store = repository
    await state.run_manager.shutdown()
    ownership = RunOwnershipConfig(heartbeat_enabled=True, lease_seconds=30, grace_seconds=1)
    state.run_manager = RunManager(store=repository, run_ownership_config=ownership, worker_id="worker-a")
    peer = RunManager(store=repository, run_ownership_config=ownership, worker_id="worker-b")
    loop = asyncio.get_running_loop()
    taken_over = []

    async def peer_takeover():
        # The peer sees an expired lease (clock skew or a stalled owner) that
        # the owning worker still believes is live.
        async with repository._sf() as session:
            await session.execute(update(RunRow).where(RunRow.thread_id == thread).values(lease_expires_at=datetime.now(UTC) - timedelta(minutes=1)))
            await session.commit()
        taken_over.extend(await peer.reconcile_orphaned_inflight_runs(error="reclaimed by worker-b", stop_reason="orphan_recovered"))

    import app.gateway.services as services

    assemble = services.resolve_agent_factory("lead_agent")

    def factory_with_takeover(*, config):
        asyncio.run_coroutine_threadsafe(peer_takeover(), loop).result(timeout=5)
        return assemble(config=config)

    monkeypatch.setattr("app.gateway.services.resolve_agent_factory", lambda _: factory_with_takeover)
    try:
        thread = await runs.create_thread(thread_id="takeover-during-assembly")
        run = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "must not run"}]})
        record = await state.run_manager.get(run.run_id)
        await asyncio.wait({record.task}, timeout=5)
        assert [record.run_id for record in taken_over] == [run.run_id]
        row = await repository.get(run.run_id, user_id=None)
        assert row["status"] == "error"
        assert row["error"] == "reclaimed by worker-b"
        assert row["stop_reason"] == "orphan_recovered"
        assert EVIDENCE_KEY not in row["metadata"]
        assert record.ownership_lost
        assert not handles
        # The owner's renewal stays rejected, so the peer's outcome is final.
        await state.run_manager._renew_leases()
        assert (await repository.get(run.run_id, user_id=None))["status"] == "error"
    finally:
        await state.run_manager.shutdown()
        await _cleanup()


@pytest.mark.asyncio
async def test_durable_configuration_revision_survives_host_replacement_and_rotation(host, monkeypatch):
    control, request, load_user = host
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: SimpleNamespace(model_dump=lambda **kw: {"model": "test"}))
    monkeypatch.setattr("deerflow.config.extensions_config.get_extensions_config", lambda: SimpleNamespace(model_dump=lambda **kw: {}))
    secret = SimpleNamespace(jwt_secret="stable-test-signing-key")
    monkeypatch.setattr("app.gateway.auth.config.get_auth_config", lambda: secret)
    first = control.bind(request)
    durable = await first.configuration_revision(assistant_ids=["lead_agent"], durable=True)
    ephemeral = await first.configuration_revision(assistant_ids=["lead_agent"])
    control.close()
    second = GatewayAgentRunsHost(request.app, load_user=load_user).bind(request)
    assert durable == await second.configuration_revision(assistant_ids=["lead_agent"], durable=True)
    assert ephemeral != await second.configuration_revision(assistant_ids=["lead_agent"])
    secret.jwt_secret = "rotated"
    assert durable != await second.configuration_revision(assistant_ids=["lead_agent"], durable=True)
    load_user.return_value = None
    with pytest.raises(AgentRunError):
        await second.configuration_revision(assistant_ids=["lead_agent"], durable=True)


@pytest.mark.asyncio
async def test_execution_fence_namespace_and_host_prerequisites(runtime):
    from deerflow_extension_api import ExecutionFence

    runs, state, request, _, _ = runtime
    runs = runs.for_plugin("test.fenced")
    thread_id = await runs.create_thread(thread_id="fenced-thread")
    with pytest.raises(AgentRunError, match="belong to this plugin"):
        await runs.start(thread_id=thread_id, input={}, execution_fence=ExecutionFence("other", "workflow", "owner", 1))
    with pytest.raises(AgentRunError, match="heartbeats"):
        await runs.start(thread_id=thread_id, input={}, execution_fence=ExecutionFence("test.fenced", "workflow", "owner", 1))


@pytest.mark.asyncio
async def test_host_forwards_fence_to_atomic_admission(runtime, monkeypatch, tmp_path):
    from deerflow_extension_api import ExecutionFence
    from sqlalchemy import insert
    from test_run_repository import _cleanup, _make_repo

    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.persistence.extension_leases.model import ExtensionExecutionLeaseRow
    from deerflow.runtime import RunManager

    runs, state, request, _, _ = runtime
    repository = await _make_repo(tmp_path)
    state.run_store = repository
    await state.run_manager.shutdown()
    state.run_manager = RunManager(store=repository, run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
    # Transport is irrelevant to this admission test; advertise its prerequisite
    # without starting Redis. The actual host/manager/store admission path is real.
    monkeypatch.setattr(type(state.stream_bridge), "supports_cross_process", True, raising=False)
    monkeypatch.setattr(type(state.stream_bridge), "start_producer_lease", AsyncMock(return_value=True), raising=False)
    runs = runs.for_plugin("test.fenced")
    thread_id = await runs.create_thread(thread_id="fenced-host-thread")
    async with repository._sf() as session:
        await session.execute(insert(ExtensionExecutionLeaseRow).values(namespace="test.fenced", resource_id="workflow", user_id=str(request.state.user.id), holder_id="new", epoch=2, expires_at=9999999999))
        await session.commit()
    try:
        with pytest.raises(AgentRunError) as failure:
            await runs.start(thread_id=thread_id, input={"messages": [{"role": "user", "content": "must not execute"}]}, execution_fence=ExecutionFence("test.fenced", "workflow", "old", 1))
        assert failure.value.status_code == 409
        assert "execution fence" in str(failure.value)
    finally:
        await state.run_manager.shutdown()
        await _cleanup()


@pytest.mark.asyncio
async def test_configuration_revision_canonicalizes_sets_but_preserves_list_order(host, monkeypatch):
    class OrderedSet(set):
        def __init__(self, values):
            super().__init__(values)
            self.values = values

        def __iter__(self):
            return iter(self.values)

    control, request, _ = host
    data = {"tools": ["first", "second"], "exempt_tools": OrderedSet(["task", "present_files"])}

    # Pydantic JSON mode loses the distinction between sets and ordered lists.
    def dump(**kwargs):
        return {**data, "exempt_tools": list(data["exempt_tools"])} if kwargs.get("mode") == "json" else data

    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: SimpleNamespace(model_dump=dump))
    monkeypatch.setattr("deerflow.config.extensions_config.get_extensions_config", lambda: SimpleNamespace(model_dump=lambda **kw: {}))
    runs = control.bind(request)
    before = await runs.configuration_revision(assistant_ids=["lead_agent"], durable=True)
    data["exempt_tools"] = OrderedSet(["present_files", "task"])
    assert before == await runs.configuration_revision(assistant_ids=["lead_agent"], durable=True)
    data["tools"].reverse()
    assert before != await runs.configuration_revision(assistant_ids=["lead_agent"], durable=True)


@pytest.mark.asyncio
async def test_capture_authority_snapshots_the_session_ceiling(host, monkeypatch):
    control, request, _ = host
    runs = control.bind(request)
    handler = AsyncMock(return_value=SimpleNamespace(thread_id="thread-a"))
    monkeypatch.setattr("app.gateway.routers.threads.create_thread", handler)
    assert await runs.create_thread() == "thread-a"
    captured = runs.capture_authority()
    assert captured == {
        "token_version": request.state.user.token_version,
        "source": "session",
        "permissions": sorted(request.state.auth.permissions),
    }


@pytest.mark.asyncio
async def test_restore_delegated_authority_enforces_validator_per_operation(host, monkeypatch):
    control, request, load_user = host
    handler = AsyncMock(return_value=SimpleNamespace(thread_id="thread-a"))
    monkeypatch.setattr("app.gateway.routers.threads.create_thread", handler)
    calls = []

    async def validator():
        calls.append(1)
        if len(calls) > 1:
            raise PermissionError("grant revoked by the owner")

    runs = await control.restore_delegated_authority(
        user_id=str(request.state.user.id),
        grant={"token_version": request.state.user.token_version, "source": "session", "permissions": ["threads:write"]},
        validator=validator,
        plugin_namespace="workflows",
    )
    assert await runs.create_thread() == "thread-a"
    with pytest.raises(AgentRunError, match="Delegated authorization revoked"):
        await runs.create_thread()
    assert handler.await_count == 1


@pytest.mark.asyncio
async def test_restore_delegated_authority_maps_validator_errors_to_403(host, monkeypatch):
    control, request, _ = host
    handler = AsyncMock(return_value=SimpleNamespace(thread_id="thread-a"))
    monkeypatch.setattr("app.gateway.routers.threads.create_thread", handler)

    async def validator():
        raise AgentRunError(403, "Workflow recovery grant expired or revoked")

    runs = await control.restore_delegated_authority(
        user_id=str(request.state.user.id),
        grant={"token_version": request.state.user.token_version, "source": "session", "permissions": ["threads:write"]},
        validator=validator,
    )
    with pytest.raises(AgentRunError, match="grant expired or revoked"):
        await runs.create_thread()
    assert handler.await_count == 0


@pytest.mark.asyncio
async def test_restore_delegated_authority_rejects_stale_grants(host):
    control, request, load_user = host
    user = request.state.user
    load_user.return_value = user.model_copy(update={"token_version": user.token_version + 1})
    with pytest.raises(AgentRunError, match="Delegated authorization revoked"):
        await control.restore_delegated_authority(
            user_id=str(user.id),
            grant={"token_version": user.token_version, "source": "session", "permissions": ["threads:write"]},
        )
    with pytest.raises(AgentRunError, match="Invalid delegated authority"):
        await control.restore_delegated_authority(
            user_id=str(user.id),
            grant={"token_version": user.token_version, "source": "pat", "permissions": ["threads:write"]},
        )
    with pytest.raises(AgentRunError, match="Invalid delegated authority"):
        await control.restore_delegated_authority(
            user_id=str(user.id),
            grant={"token_version": user.token_version, "source": "session", "permissions": [1]},
        )


@pytest.mark.asyncio
async def test_restored_delegated_handle_is_plugin_scoped_with_extension_origin(host):
    control, request, _ = host
    runs = await control.restore_delegated_authority(
        user_id=str(request.state.user.id),
        grant={"token_version": request.state.user.token_version, "source": "session", "permissions": ["threads:write"]},
        plugin_namespace="workflows",
    )
    assert runs.for_plugin("workflows") is runs
    assert runs._origin == {"kind": "extension", "namespace": "workflows"}
    with pytest.raises(AgentRunError, match="already bound"):
        runs.for_plugin("other")


@pytest_asyncio.fixture
async def worker_gateway(runtime, tmp_path):
    import asyncio

    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.gateway.coordination_workers import CoordinationWorkers
    from app.gateway.routers import coordination, thread_runs
    from deerflow.persistence.bootstrap import bootstrap_schema
    from deerflow.persistence.channel_connections.sql import ChannelConnectionRepository
    from deerflow.persistence.coordination.workers import CoordinationWorkerRepository
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.user.model import UserRow
    from deerflow.runtime import RunManager
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    runs, state, request, entered, _ = runtime
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'workers.db'}")
    # Match the Gateway journal mode so concurrent readers do not block worker commits.
    async with engine.connect() as connection:
        await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    await bootstrap_schema(engine, backend="sqlite")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory.begin() as session:
        session.add(UserRow(id=str(request.state.user.id), email=request.state.user.email))
    state.run_store = RunRepository(factory)
    await state.run_manager.shutdown()
    state.run_manager = RunManager(store=state.run_store)
    state.coordination_workers = CoordinationWorkers(CoordinationWorkerRepository(factory), state.agent_runs_host, ChannelConnectionRepository(factory))
    state.release_worker = asyncio.Event()
    state.observed_worker_settings = []
    request.app.include_router(coordination.router)
    request.app.include_router(thread_runs.router)

    async def authenticated(scope, receive, send):
        token = set_current_user(request.state.user)
        try:
            await request.app({**scope, "state": dict(request.scope["state"])}, receive, send)
        finally:
            reset_current_user(token)

    try:
        async with AsyncClient(transport=ASGITransport(app=authenticated), base_url="http://gateway") as client:
            yield client, runs, state, entered, str(request.state.user.id)
    finally:
        await state.coordination_workers.close()
        await state.run_manager.shutdown()
        await engine.dispose()


@pytest.mark.asyncio
async def test_managed_worker_task_list_requires_owner_read_access(worker_gateway, host):
    client, _, state, _, owner = worker_gateway
    repo = state.coordination_workers.repo
    settings = {"recursion_limit": 400, "thinking_enabled": False}
    task = await repo.create(owner, request_id="list", objective="Review", project_id="project", run_settings=settings)
    legacy = await repo.create(owner, request_id="elsewhere", objective="Unassigned")
    await repo.create("another-user", request_id="list", objective="Private work", project_id="project")

    _, request, _ = host
    request.state.auth = AuthContext(request.state.user, ["runs:read"])
    url = "/api/coordination/tasks"
    response = await client.get(url, params={"status": "queued", "project_id": "project", "limit": 1})
    assert response.status_code == 200
    (summary,) = response.json()
    assert summary == {
        "id": task["id"],
        "objective": "Review",
        "project_id": "project",
        "status": "queued",
        "run_settings": settings,
        "created_at": summary["created_at"],
        "updated_at": summary["updated_at"],
    }
    assert summary["run_settings"]["thinking_enabled"] is False
    all_tasks = (await client.get(url)).raise_for_status().json()
    assert {row["id"]: row["run_settings"] for row in all_tasks} == {task["id"]: settings, legacy["id"]: None}
    assert (await client.get(url, params={"status": "pending"})).status_code == 422
    assert (await client.get(url, params={"limit": 101})).status_code == 422
    assert (await client.get(url, params={"offset": -1})).status_code == 422

    request.state.auth = AuthContext(request.state.user, ["runs:create"])
    assert (await client.get(url)).status_code == 403


async def _wait_for_worker(client, task_id, section, field, value):
    import asyncio

    async with asyncio.timeout(12):
        while True:
            response = await client.get(f"/api/coordination/tasks/{task_id}")
            response.raise_for_status()
            view = response.json()
            if view[section][field] == value:
                return view
            await asyncio.sleep(0.05)


async def _submit_screenshot(client, url, request_id, text, screenshot, *, mode="queue"):
    import json

    return await client.post(
        url,
        data={"input": json.dumps({"request_id": request_id, "text": text, "mode": mode})},
        files=[("files", ("screenshot.png", screenshot, "image/png"))],
    )


def _png(color):
    from io import BytesIO

    from PIL import Image

    output = BytesIO()
    Image.new("RGB", (1, 1), color).save(output, format="PNG")
    return output.getvalue()


@pytest.mark.asyncio
async def test_queued_attachments_are_delivered_in_order_and_cancelled_bytes_are_discarded(worker_gateway, monkeypatch):
    import asyncio

    from sqlalchemy.exc import OperationalError

    from deerflow.config.paths import get_paths

    client, runs, state, entered, owner = worker_gateway
    thread = await runs.create_thread(thread_id="queue-with-attachments")
    uploads = get_paths().sandbox_uploads_dir(thread, user_id=owner)
    staging = get_paths().thread_dir(thread, user_id=owner) / ".queued-uploads"
    first_png, second_png, cancelled_png = (_png(color) for color in ("red", "blue", "green"))
    observed = asyncio.Queue()
    finish_first_followup = asyncio.Event()

    def contents(directory):
        return {path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    async def observe_uploads(prompt, runtime):
        observed.put_nowait((prompt, runtime.context["run_id"], await asyncio.to_thread(contents, uploads)))
        if prompt == "first follow-up":
            await finish_first_followup.wait()

    state.present_worker_report = observe_uploads
    initial = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "wait"}]})
    inputs_url = f"/api/threads/{thread}/runs/{initial.run_id}/inputs"
    thread_inputs = f"/api/threads/{thread}/inputs"

    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert (await _submit_screenshot(client, inputs_url, "steer", "update now", first_png, mode="steer")).status_code == 422
        assert await asyncio.to_thread(contents, staging) == set()

        # An older worker has no capability marker in its persisted state.
        def remove_queue_attachment_capability(inputs, _row):
            assert inputs.pop("queue_attachments") is True

        def restore_queue_attachment_capability(inputs, _row):
            inputs["queue_attachments"] = True

        await state.run_store.mutate_run_inputs(initial.run_id, remove_queue_attachment_capability, user_id=owner)
        assert (await _submit_screenshot(client, inputs_url, "old-worker", "old worker", first_png)).status_code == 409
        assert not await asyncio.to_thread(staging.exists)
        await state.run_store.mutate_run_inputs(initial.run_id, restore_queue_attachment_capability, user_id=owner)

        async def fail_before_input_write(*args, **kwargs):
            assert await asyncio.to_thread(contents, staging) == {first_png}
            raise OperationalError("UPDATE runs", {}, OSError("RunStore write unavailable"))

        with monkeypatch.context() as patch:
            patch.setattr(state.run_store, "mutate_run_inputs", fail_before_input_write)
            with pytest.raises(OperationalError, match="RunStore write unavailable"):
                await _submit_screenshot(client, inputs_url, "failed-write", "failed write", first_png)
        assert await asyncio.to_thread(contents, staging) == set()

        first = (await _submit_screenshot(client, inputs_url, "first", "first follow-up", first_png)).raise_for_status().json()
        repeated = (await _submit_screenshot(client, inputs_url, "first", "first follow-up", first_png)).raise_for_status().json()
        assert first == repeated
        assert first["files"] == [{"filename": "screenshot.png", "size": len(first_png)}]
        assert (await _submit_screenshot(client, inputs_url, "first", "first follow-up", second_png)).status_code == 409
        (await _submit_screenshot(client, inputs_url, "second", "second follow-up", second_png)).raise_for_status()
        (await _submit_screenshot(client, inputs_url, "cancelled", "cancel this", cancelled_png)).raise_for_status()
        entries = (await client.get(thread_inputs)).raise_for_status().json()["items"]
        assert [(entry["id"], entry["status"], entry["files"][0]["filename"]) for entry in entries] == [
            ("first", "pending", "screenshot.png"),
            ("second", "pending", "screenshot.png"),
            ("cancelled", "pending", "screenshot.png"),
        ]
        assert await asyncio.to_thread(contents, uploads) == set()
        assert cancelled_png in await asyncio.to_thread(contents, staging)
        (await client.delete(f"{inputs_url}/cancelled")).raise_for_status()
        assert cancelled_png not in await asyncio.to_thread(contents, staging)

        state.release_worker.set()
        assert await asyncio.wait_for(observed.get(), 5) == ("wait", initial.run_id, set())
        prompt, first_run, visible = await asyncio.wait_for(observed.get(), 5)
        assert prompt == "first follow-up" and visible == {first_png}
        finish_first_followup.set()
        prompt, second_run, visible = await asyncio.wait_for(observed.get(), 5)
        assert prompt == "second follow-up" and visible == {first_png, second_png}
        assert (await runs.wait(thread_id=thread, run_id=second_run, timeout=5)).status == "success"

        retried = (await client.post(f"{inputs_url}/first/retry")).raise_for_status().json()
        assert retried["run_id"] == first_run
        assert (await client.post(f"{inputs_url}/cancelled/retry")).status_code == 409
        records = await state.run_manager.list_by_thread(thread, user_id=owner)
        assert {record.run_id for record in records} == {initial.run_id, first_run, second_run}
        assert len([path for path in uploads.rglob("*") if path.is_file()]) == 2
        assert await asyncio.to_thread(contents, staging) == set()
    finally:
        state.release_worker.set()
        finish_first_followup.set()

    messages = (await runs.get_state(thread_id=thread))["values"]["messages"]
    by_prompt = {message["content"]: message.get("additional_kwargs", {}) for message in messages}
    assert "files" not in by_prompt["wait"]
    (first_file,) = by_prompt["first follow-up"]["files"]
    (second_file,) = by_prompt["second follow-up"]["files"]
    assert first_file["filename"] == "screenshot.png"
    assert second_file["filename"] == "screenshot_1.png"
    root = "/mnt/user-data/uploads/"
    assert (uploads / first_file["path"].removeprefix(root)).read_bytes() == first_png
    assert (uploads / second_file["path"].removeprefix(root)).read_bytes() == second_png


@pytest.mark.asyncio
async def test_startup_sweep_removes_published_queue_stage_after_delete_failure(worker_gateway, monkeypatch):
    import asyncio
    from datetime import UTC, datetime, timedelta

    from app.gateway import run_input_files
    from app.gateway.run_input_cleanup import cleanup_abandoned_queued_uploads
    from deerflow.config.paths import get_paths

    client, runs, state, entered, owner = worker_gateway
    paths = get_paths()
    thread = await runs.create_thread(thread_id="queue-published-stage")
    screenshot = _png("blue")
    staging_root = paths.thread_dir(thread, user_id=owner) / ".queued-uploads"
    initial = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "wait"}]})
    inputs_url = f"/api/threads/{thread}/runs/{initial.run_id}/inputs"
    remove = run_input_files.shutil.rmtree
    failed_deletions = []

    try:
        await asyncio.wait_for(entered.wait(), 5)
        (await _submit_screenshot(client, inputs_url, "attachment", "read screenshot", screenshot)).raise_for_status()
        (stage,) = staging_root.iterdir()

        def fail_stage_removal(directory, *args, **kwargs):
            if os.path.basename(directory) == stage.name:
                failed_deletions.append(directory)
                raise PermissionError("temporary staging deletion failure")
            return remove(directory, *args, **kwargs)

        with monkeypatch.context() as publish_patch:
            publish_patch.setattr(run_input_files.shutil, "rmtree", fail_stage_removal)
            state.release_worker.set()
            source = await state.run_manager.get(initial.run_id, user_id=owner)
            await asyncio.wait_for(asyncio.shield(source.task), 5)
    finally:
        state.release_worker.set()

    assert len(failed_deletions) == 1
    (receipt,) = (await client.get(f"/api/threads/{thread}/inputs")).raise_for_status().json()["items"]
    assert receipt["status"] == "applied"
    assert receipt["files"] == [{"filename": "screenshot.png", "size": len(screenshot)}]
    upload = paths.sandbox_uploads_dir(thread, user_id=owner) / "screenshot.png"
    assert upload.read_bytes() == screenshot
    upload.unlink()
    assert (stage / "0").read_bytes() == screenshot
    old = (datetime.now(UTC) - timedelta(days=7)).timestamp()
    os.utime(stage, (old, old))

    assert await cleanup_abandoned_queued_uploads(state.run_store, paths) == 1
    assert not stage.exists()


@pytest.mark.asyncio
async def test_attachment_only_queue_retry_reconciles_a_lost_dispatch_receipt(worker_gateway, monkeypatch):
    import asyncio

    from deerflow.config.paths import get_paths
    from deerflow.runtime.runs.inputs import RunInputs

    client, runs, state, entered, owner = worker_gateway
    thread = await runs.create_thread(thread_id="queue-attachment-retry")
    screenshot = _png("purple")
    admitted = asyncio.Event()
    lost_receipt = None
    dispatched = RunInputs.dispatched

    async def fail_first_receipt(self, input_id, run_id, *, attempt=0):
        nonlocal lost_receipt
        if input_id == "attachment" and lost_receipt is None:
            # Fail the receipt write after ordinary admission already succeeded.
            lost_receipt = run_id
            admitted.set()
            raise OSError("receipt write failed after admission")
        await dispatched(self, input_id, run_id, attempt=attempt)

    monkeypatch.setattr(RunInputs, "dispatched", fail_first_receipt)
    initial = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "wait"}]})
    inputs_url = f"/api/threads/{thread}/runs/{initial.run_id}/inputs"
    try:
        await asyncio.wait_for(entered.wait(), 5)
        receipt = (await _submit_screenshot(client, inputs_url, "attachment", "", screenshot)).raise_for_status().json()
        assert receipt["status"] == "pending"
    finally:
        state.release_worker.set()

    await asyncio.wait_for(admitted.wait(), 5)
    assert (await runs.wait(thread_id=thread, run_id=lost_receipt, timeout=5)).status == "success"
    before_retry = (await client.get(f"/api/threads/{thread}/inputs")).raise_for_status().json()["items"]
    assert before_retry[0]["status"] == "dispatching"
    reply = (await client.post(f"{inputs_url}/attachment/retry")).raise_for_status().json()
    assert reply == {"run_id": lost_receipt}
    after_retry = (await client.get(f"/api/threads/{thread}/inputs")).raise_for_status().json()["items"]
    assert after_retry[0]["status"] == "applied"
    records = await state.run_manager.list_by_thread(thread, user_id=owner)
    assert {record.run_id for record in records} == {initial.run_id, lost_receipt}
    uploads = get_paths().sandbox_uploads_dir(thread, user_id=owner)
    assert [path.read_bytes() for path in uploads.rglob("*") if path.is_file()] == [screenshot]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["list_then_retry", "retry", "remove"])
async def test_queued_attachment_can_recover_when_child_stops_before_publication(worker_gateway, monkeypatch, action):
    import asyncio

    from deerflow.config.paths import get_paths
    from deerflow.runtime import RunManager
    from deerflow.runtime.runs.inputs import RunInputs

    client, runs, state, entered, owner = worker_gateway
    thread = await runs.create_thread(thread_id="queue-unstarted-child")
    screenshot = _png("purple")
    paths = get_paths()
    staging = paths.thread_dir(thread, user_id=owner) / ".queued-uploads"
    start_child = asyncio.Event()
    pending_child = asyncio.Event()
    receipt_written = asyncio.Event()
    first_child = None
    try_start = state.run_manager.try_start
    dispatched = RunInputs.dispatched
    initial = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "wait"}]})
    thread_inputs = f"/api/threads/{thread}/inputs"
    inputs_url = f"/api/threads/{thread}/runs/{initial.run_id}/inputs"
    input_url = f"{inputs_url}/attachment"

    async def hold_first_child(run_id):
        nonlocal first_child
        if first_child is None:
            first_child = run_id
            pending_child.set()
            await start_child.wait()
        return await try_start(run_id)

    async def observe_receipt(self, input_id, run_id, *, attempt=0):
        await dispatched(self, input_id, run_id, attempt=attempt)
        if input_id == "attachment":
            receipt_written.set()

    try:
        await asyncio.wait_for(entered.wait(), 5)
        monkeypatch.setattr(state.run_manager, "try_start", hold_first_child)
        monkeypatch.setattr(RunInputs, "dispatched", observe_receipt)
        (await _submit_screenshot(client, inputs_url, "attachment", "read screenshot", screenshot)).raise_for_status()
        (stage,) = staging.iterdir()
        state.release_worker.set()
        await asyncio.wait_for(pending_child.wait(), 5)
        await asyncio.wait_for(receipt_written.wait(), 5)
        assert (await runs.get(thread_id=thread, run_id=first_child)).status == "pending"
        (receipt,) = (await client.get(thread_inputs)).raise_for_status().json()["items"]
        assert receipt["status"] == "dispatching"
        assert receipt["run_id"] == first_child

        if action == "remove":
            # A restarted Gateway sees the durable child but has no worker for it.
            restarted = RunManager(store=state.run_store)
            recovered = await restarted.reconcile_orphaned_inflight_runs(error="Gateway restarted", stop_reason="orphan_recovered")
            assert [run.run_id for run in recovered] == [first_child]
            (await client.delete(input_url)).raise_for_status()
            assert not stage.exists()
        else:
            await runs.cancel(thread_id=thread, run_id=first_child)
            start_child.set()
            child = await state.run_manager.get(first_child, user_id=owner)
            await asyncio.wait_for(asyncio.shield(child.task), 5)
            if action == "list_then_retry":
                (receipt,) = (await client.get(thread_inputs)).raise_for_status().json()["items"]
                assert receipt["status"] == "not_applied"
                assert "run_id" not in receipt
            assert stage.is_dir()
            reply = (await client.post(f"{input_url}/retry")).raise_for_status().json()
            assert reply["run_id"] != first_child
            assert (await client.post(f"{input_url}/retry")).raise_for_status().json() == reply
            assert (await runs.wait(thread_id=thread, run_id=reply["run_id"], timeout=5)).status == "success"
            assert (paths.sandbox_uploads_dir(thread, user_id=owner) / "screenshot.png").read_bytes() == screenshot
            assert not stage.exists()
    finally:
        state.release_worker.set()
        start_child.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["retry", "remove"])
async def test_queued_attachment_publication_failure_leaves_input_actionable(worker_gateway, monkeypatch, action):
    import asyncio

    from app.gateway import run_input_files
    from deerflow.config.paths import get_paths

    client, runs, state, entered, owner = worker_gateway
    thread = await runs.create_thread(thread_id="queue-attachment-publish-error")
    screenshot = _png("orange")
    uploads = get_paths().sandbox_uploads_dir(thread, user_id=owner)
    uploads.mkdir(parents=True, exist_ok=True)
    existing_screenshot = uploads / "screenshot.png"
    original = _png("white")
    existing_screenshot.write_bytes(original)
    staging_root = get_paths().thread_dir(thread, user_id=owner) / ".queued-uploads"
    attempts = []
    executions = []
    retry_entered = asyncio.Event()
    finish_retry = asyncio.Event()
    hold_retry = False
    prepare_uploads = run_input_files.prepare_published_uploads

    async def fail_first_prepare(paths, **kwargs):
        attempts.append([path.name for path in paths])
        if len(attempts) == 1:
            raise OSError("transient queued attachment I/O failure")
        await prepare_uploads(paths, **kwargs)

    async def observe_run(prompt, runtime):
        executions.append((prompt, runtime.context["run_id"]))
        if hold_retry and prompt == "analyze screenshot":
            retry_entered.set()
            await finish_retry.wait()

    monkeypatch.setattr(run_input_files, "prepare_published_uploads", fail_first_prepare)
    state.present_worker_report = observe_run
    initial = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "wait"}]})
    inputs_url = f"/api/threads/{thread}/runs/{initial.run_id}/inputs"
    input_url = f"{inputs_url}/attachment"
    thread_inputs_url = f"/api/threads/{thread}/inputs"
    try:
        await asyncio.wait_for(entered.wait(), 5)
        (await _submit_screenshot(client, inputs_url, "attachment", "analyze screenshot", screenshot)).raise_for_status()
        (stage,) = staging_root.iterdir()
    finally:
        state.release_worker.set()

    source = await state.run_manager.get(initial.run_id, user_id=owner)
    await asyncio.wait_for(asyncio.shield(source.task), 5)
    ([destination],) = attempts
    assert destination != existing_screenshot.name
    (failed,) = [record for record in await state.run_manager.list_by_thread(thread, user_id=owner) if record.run_id != initial.run_id]
    await asyncio.wait_for(asyncio.shield(failed.task), 5)
    assert failed.status == "error"
    assert executions == [("wait", initial.run_id)]
    (receipt,) = (await client.get(thread_inputs_url)).raise_for_status().json()["items"]
    assert receipt["status"] == "not_applied"
    assert any(path.read_bytes() == screenshot for path in stage.iterdir() if path.is_file())
    assert list(uploads.iterdir()) == [existing_screenshot]
    assert existing_screenshot.read_bytes() == original

    if action == "remove":
        (await client.delete(input_url)).raise_for_status()
        assert not stage.exists()
        assert (await client.post(f"{input_url}/retry")).status_code == 409
        assert executions == [("wait", initial.run_id)]
        return

    # A retry with an empty destination should still honor the name assigned
    # for the original collision.
    existing_screenshot.unlink()
    hold_retry = True
    try:
        reply = (await client.post(f"{input_url}/retry")).raise_for_status().json()
        await asyncio.wait_for(retry_entered.wait(), 5)
        assert reply["run_id"] != failed.run_id
        retry = await state.run_store.get(reply["run_id"], user_id=owner)
        (message,) = retry["kwargs"]["input"]["messages"]
        (file,) = message["additional_kwargs"]["files"]
        assert file["filename"] == destination
        assert file["path"] == f"/mnt/user-data/uploads/{destination}"
        assert (await client.post(f"{input_url}/retry")).raise_for_status().json() == reply
    finally:
        finish_retry.set()
    assert (await runs.wait(thread_id=thread, run_id=reply["run_id"], timeout=5)).status == "success"
    assert (await client.post(f"{input_url}/retry")).raise_for_status().json() == reply
    assert executions == [("wait", initial.run_id), ("analyze screenshot", reply["run_id"])]
    assert attempts == [[destination], [destination]]
    assert not stage.exists()
    assert len(list(uploads.iterdir())) == 1
    assert (uploads / destination).read_bytes() == screenshot
    records = await state.run_manager.list_by_thread(thread, user_id=owner)
    assert {record.run_id for record in records} == {initial.run_id, failed.run_id, reply["run_id"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clarify_on", "with_attachment"),
    [("wait", False), ("Draft the report", False), ("competing turn", False), ("competing turn", True)],
    ids=["initial", "queued-turn", "competing-turn", "competing-turn-with-file"],
)
async def test_queued_message_cannot_answer_a_later_clarification(worker_gateway, clarify_on, with_attachment, monkeypatch, caplog):
    import asyncio
    import json

    from deerflow.agents.human_input import extract_unanswered_human_input_request

    client, runs, state, entered, owner = worker_gateway
    caplog.set_level("INFO", logger="app.gateway.run_inputs")
    state.clarify_on = clarify_on
    thread = await runs.create_thread()
    first = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "wait"}]})
    url = f"/api/threads/{thread}/runs/{first.run_id}/inputs"
    if clarify_on == "competing turn":
        dispatch = type(runs).dispatch_input

        async def admit_competitor(handle, **kwargs):
            other = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": clarify_on}]})
            assert (await runs.wait(thread_id=thread, run_id=other.run_id)).status == "success"
            return await dispatch(handle, **kwargs)

        monkeypatch.setattr(type(runs), "dispatch_input", admit_competitor)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if clarify_on == "Draft the report":
            (await client.post(url, json={"mode": "queue", "request_id": "draft", "text": clarify_on})).raise_for_status()
        followup = "Format the result as a table"
        body = {"mode": "queue", "request_id": "format", "text": followup}
        if with_attachment:
            receipt = await client.post(url, data={"input": json.dumps(body)}, files={"files": ("notes.txt", b"notes", "text/plain")})
        else:
            receipt = await client.post(url, json=body)
        assert receipt.raise_for_status().json()["status"] == "pending"
    finally:
        state.release_worker.set()
    source = await state.run_manager.get(first.run_id, user_id=owner)
    await asyncio.wait_for(asyncio.shield(source.task), 10)
    items = (await runs.list_inputs(thread_id=thread))["items"]
    assert [(item["id"], item["status"]) for item in items] == ([("draft", "applied")] if clarify_on == "Draft the report" else []) + [("format", "not_applied")]
    messages = (await runs.get_state(thread_id=thread))["values"]["messages"]
    assert extract_unanswered_human_input_request(messages)["question"] == "Which quarter?"
    assert followup not in [message["content"] for message in messages]
    assert any("unanswered question" in record.getMessage() and first.run_id in record.getMessage() for record in caplog.records)
    if with_attachment:
        assert items[-1]["files"] == [{"filename": "notes.txt", "size": 5}]

    answer = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "Q2"}]})
    assert (await runs.wait(thread_id=thread, run_id=answer.run_id)).status == "success"
    retry = (await client.post(f"{url}/format/retry")).raise_for_status().json()
    assert (await runs.wait(thread_id=thread, run_id=retry["run_id"])).status == "success"
    messages = (await runs.get_state(thread_id=thread))["values"]["messages"]
    human = [message for message in messages if message["type"] == "human"]
    assert [message["content"] for message in human[-2:]] == ["Q2", followup]
    if with_attachment:
        assert [item["filename"] for item in human[-1]["additional_kwargs"]["files"]] == ["notes.txt"]


@pytest.mark.asyncio
async def test_queued_report_keeps_its_relative_attachment_reference(worker_gateway):
    import asyncio
    import json
    from pathlib import PurePosixPath

    from deerflow.config.paths import get_paths

    client, runs, state, entered, owner = worker_gateway
    thread = await runs.create_thread(thread_id="queue-relative-attachments")
    uploads = get_paths().sandbox_uploads_dir(thread, user_id=owner)
    report_text = "![Chart](chart.png)\n"
    chart = _png("red")
    initial = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "wait"}]})
    try:
        await asyncio.wait_for(entered.wait(), 5)
        response = await client.post(
            f"/api/threads/{thread}/runs/{initial.run_id}/inputs",
            data={"input": json.dumps({"request_id": "report", "mode": "queue", "text": "review this report"})},
            files=[("files", ("report.md", report_text.encode(), "text/markdown")), ("files", ("chart.png", chart, "image/png"))],
        )
        assert response.raise_for_status().json()["status"] == "pending"
    finally:
        state.release_worker.set()

    source = await state.run_manager.get(initial.run_id, user_id=owner)
    await asyncio.wait_for(asyncio.shield(source.task), 5)
    messages = (await runs.get_state(thread_id=thread))["values"]["messages"]
    report_message = next(message for message in messages if message["content"] == "review this report")
    files = {item["filename"]: PurePosixPath(item["path"]) for item in report_message["additional_kwargs"]["files"]}
    assert set(files) == {"report.md", "chart.png"}
    assert files["report.md"].parent / "chart.png" == files["chart.png"]
    assert (uploads / files["report.md"].name).read_text(encoding="utf-8") == report_text
    assert (uploads / files["chart.png"].name).read_bytes() == chart


async def _queue_behind_worker_question(worker_gateway):
    import asyncio

    client, _, state, entered, _ = worker_gateway
    state.clarify_on = "wait"
    first = (await client.post("/api/coordination/tasks", json={"request_id": "clarify", "objective": "wait"})).raise_for_status().json()
    thread = first["assignment"]["thread_id"]
    run_id = first["execution"]["run_id"]
    followup = "Format the result as a table"
    try:
        await asyncio.wait_for(entered.wait(), 5)
        queued = await client.post(f"/api/threads/{thread}/runs/{run_id}/inputs", json={"mode": "queue", "request_id": "format", "text": followup})
        assert queued.raise_for_status().json()["status"] == "pending"
    finally:
        state.release_worker.set()
    return first["task"]["id"], thread, run_id, followup


async def _assert_worker_question_pending(worker_gateway, task_id, thread):
    import asyncio

    from deerflow.agents.human_input import extract_unanswered_human_input_request

    client, _, state, _, owner = worker_gateway
    workers = state.coordination_workers
    if driver := workers._drivers.get((owner, task_id)):
        await asyncio.wait_for(asyncio.shield(driver), 10)
    (receipt,) = (await client.get(f"/api/threads/{thread}/inputs")).raise_for_status().json()["items"]
    assert receipt["status"] == "pending" and "run_id" not in receipt
    assert (await workers.repo.view(owner, task_id))["execution"]["status"] == "waiting_for_clarification"
    runs, _ = await workers.authority(owner, task_id)
    messages = (await runs.get_state(thread_id=thread))["values"]["messages"]
    assert extract_unanswered_human_input_request(messages)["question"] == "Which quarter?"


async def _answer_worker(client, thread, key="answer"):
    answer = {"input": {"messages": [{"role": "user", "content": "Q2"}]}}
    response = await client.post(f"/api/threads/{thread}/runs", json=answer, headers={"Idempotency-Key": key})
    return response.raise_for_status().json()["run_id"]


async def _assert_worker_reply_order(worker_gateway, task_id, thread, followup, answer_id):
    client, _, state, _, owner = worker_gateway
    await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    (receipt,) = (await client.get(f"/api/threads/{thread}/inputs")).raise_for_status().json()["items"]
    assert receipt["status"] == "applied" and receipt["run_id"] != answer_id
    runs, _ = await state.coordination_workers.authority(owner, task_id)
    messages = (await runs.get_state(thread_id=thread))["values"]["messages"]
    assert [message["content"] for message in messages if message["type"] == "human"] == ["wait", "Q2", followup]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_timing", ["after_recovery", "during_settlement"])
async def test_managed_worker_keeps_queued_text_until_clarification_is_answered(worker_gateway, monkeypatch, reply_timing):
    import asyncio

    client, runs, state, _, _ = worker_gateway
    workers = state.coordination_workers
    at_settlement, allow_settlement = asyncio.Event(), asyncio.Event()
    if reply_timing == "during_settlement":
        settle = workers.repo.settle

        async def gated_settle(*args, **kwargs):
            if not at_settlement.is_set():
                at_settlement.set()
                await allow_settlement.wait()
            return await settle(*args, **kwargs)

        monkeypatch.setattr(workers.repo, "settle", gated_settle)
    task_id, thread, _, followup = await _queue_behind_worker_question(worker_gateway)
    if reply_timing == "during_settlement":
        # Release the driver only after the request has seen this run's question.
        try:
            await asyncio.wait_for(at_settlement.wait(), 10)
            read_question = type(runs).coordination_awaiting_reply

            async def unblock_after_read(handle, **kwargs):
                waiting = await read_question(handle, **kwargs)
                if waiting:
                    allow_settlement.set()
                return waiting

            monkeypatch.setattr(type(runs), "coordination_awaiting_reply", unblock_after_read)
            answer_id = await asyncio.wait_for(_answer_worker(client, thread), 10)
            assert allow_settlement.is_set()
        finally:
            allow_settlement.set()
    else:
        await _assert_worker_question_pending(worker_gateway, task_id, thread)
        await _restart_coordination(state)
        answer_id = await _answer_worker(client, thread)
    await _assert_worker_reply_order(worker_gateway, task_id, thread, followup, answer_id)
    assert await _answer_worker(client, thread) == answer_id


@pytest.mark.asyncio
async def test_worker_recovers_question_saved_before_run_shutdown(worker_gateway, monkeypatch, tmp_path):
    import asyncio

    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    from deerflow.persistence.coordination.workers import WORKER_CHECKPOINT_RUN, WORKER_SHUTDOWN
    from deerflow.runtime.runs import worker

    client, runs, state, _, _ = worker_gateway
    saved = asyncio.Event()
    release = asyncio.Event()
    produced = worker._produced_output_paths

    async def pause_after_graph(*args, **kwargs):
        if not saved.is_set():
            saved.set()
            await release.wait()
        return await produced(*args, **kwargs)

    path = str(tmp_path / "checkpoints.sqlite")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        state.checkpointer = saver
        monkeypatch.setattr(worker, "_produced_output_paths", pause_after_graph)
        try:
            task_id, thread, run_id, followup = await _queue_behind_worker_question(worker_gateway)
            await asyncio.wait_for(saved.wait(), 10)
            await state.coordination_workers.close()
            await state.run_manager.shutdown()
        finally:
            release.set()
        assert (await runs.wait_coordination_worker(thread_id=thread, run_id=run_id)).stop_reason == WORKER_SHUTDOWN
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        state.checkpointer = saver
        checkpoint = await runs.get_state(thread_id=thread)
        assert checkpoint["metadata"][WORKER_CHECKPOINT_RUN] == run_id and not checkpoint["next"]
        await _restart_coordination(state)
        await _assert_worker_question_pending(worker_gateway, task_id, thread)
        answer_id = await _answer_worker(client, thread)
        await _assert_worker_reply_order(worker_gateway, task_id, thread, followup, answer_id)


@pytest.mark.asyncio
async def test_worker_retries_answer_that_failed_before_graph_entry(worker_gateway, monkeypatch):
    from app.gateway import services

    client, runs, _, _, _ = worker_gateway
    task_id, thread, _, followup = await _queue_behind_worker_question(worker_gateway)
    await _assert_worker_question_pending(worker_gateway, task_id, thread)
    assemble = services.resolve_agent_factory("lead_agent")
    failed = []

    def fail_once(*, config):
        if not failed and "run_id" in config["context"]:
            failed.append(config["context"]["run_id"])
            raise RuntimeError("answer assembly failed")
        return assemble(config=config)

    monkeypatch.setattr(services, "resolve_agent_factory", lambda _: fail_once)
    answer_id = await _answer_worker(client, thread)
    run = await runs.wait_coordination_worker(thread_id=thread, run_id=answer_id)
    assert failed == [run.run_id] and run.status == "error"
    await _assert_worker_question_pending(worker_gateway, task_id, thread)
    assert await _answer_worker(client, thread) == answer_id
    retry_id = await _answer_worker(client, thread, key="retry")
    assert retry_id != answer_id
    await _assert_worker_reply_order(worker_gateway, task_id, thread, followup, retry_id)


@pytest.mark.asyncio
async def test_worker_does_not_reopen_question_after_answer_reaches_graph(worker_gateway):
    client, runs, state, _, _ = worker_gateway
    task_id, thread, _, followup = await _queue_behind_worker_question(worker_gateway)
    await _assert_worker_question_pending(worker_gateway, task_id, thread)

    async def fail_after_input(prompt, runtime):
        if prompt == "Q2":
            raise RuntimeError("failed after saving reply")

    state.present_worker_report = fail_after_input
    answer_id = await _answer_worker(client, thread)
    run = await runs.wait_coordination_worker(thread_id=thread, run_id=answer_id)
    assert run.status == "error" and "failed after saving reply" in run.error
    await _assert_worker_reply_order(worker_gateway, task_id, thread, followup, answer_id)


@pytest.mark.asyncio
async def test_cancelling_worker_clarification_closes_its_execution(worker_gateway):
    client, _, state, _, _ = worker_gateway
    state.clarify_on = "Draft the report"
    url = "/api/coordination/tasks"
    created = (await client.post(url, json={"request_id": "clarify-cancel", "objective": state.clarify_on})).raise_for_status().json()
    task_id = created["task"]["id"]
    waiting = await _wait_for_worker(client, task_id, "execution", "status", "waiting_for_clarification")
    (await client.post(f"{url}/{task_id}/cancel", json={"expected_revision": waiting["task"]["revision"]})).raise_for_status()
    stopped = await _wait_for_worker(client, task_id, "task", "status", "cancelled")
    assert stopped["execution"]["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("followup_report", [None, b"revised report"], ids=["text-followup", "same-name-file"])
async def test_managed_worker_routes_followups_and_retains_the_producing_runs_file(worker_gateway, followup_report):
    import asyncio
    from uuid import uuid4

    from langchain_core.messages import AIMessage, ToolMessage
    from langgraph.types import Command

    from deerflow.config.paths import get_paths
    from deerflow.persistence.coordination.sql import TaskNotFound

    client, runs, state, entered, owner = worker_gateway

    async def present_report(prompt, runtime):
        assert runtime.context["subagent_enabled"] is True
        report = b"original report" if prompt == "wait" else followup_report
        if report is not None:
            outputs = get_paths().sandbox_outputs_dir(runtime.context["thread_id"], user_id=owner)
            await asyncio.to_thread(outputs.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread((outputs / "report.txt").write_bytes, report)
            journal = runtime.context["__run_journal"]
            journal._remember_current_run_tool_calls(AIMessage(content="", tool_calls=[{"id": "present", "name": "present_files", "args": {}}]), caller="lead_agent")
            journal.on_tool_end(Command(update={"artifacts": ["/mnt/user-data/outputs/report.txt"], "messages": [ToolMessage("Presented", tool_call_id="present")]}), run_id=uuid4())

    state.present_worker_report = present_report
    url = "/api/coordination/tasks"
    body = {"request_id": "dispatch", "objective": "wait"}
    first = (await client.post(url, json=body)).raise_for_status().json()
    task_id, thread, run = first["task"]["id"], first["assignment"]["thread_id"], first["execution"]["run_id"]
    assert first["task"]["project_id"] is None and (await client.post(url, json=body)).json()["execution"]["run_id"] == run
    await asyncio.wait_for(entered.wait(), 10)
    thread_url = f"/api/threads/{thread}"
    inbox_url = f"{url}/{task_id}/inputs"
    (await client.post(inbox_url, json={"request_id": "task-input", "content": "task follow-up"})).raise_for_status()
    followup = {"request_id": "fix", "mode": "queue", "text": "new requirement"}
    receipt = (await client.post(f"{thread_url}/runs/{run}/inputs", json=followup)).raise_for_status().json()
    assert receipt["status"] == "pending"
    assert (await client.post(f"{thread_url}/runs/{run}/inputs", json=followup)).json() == receipt
    direct = asyncio.create_task(client.post(f"{thread_url}/runs", json={"input": {"messages": [{"type": "human", "content": [{"type": "text", "text": "final instruction"}]}]}}))
    try:
        await _wait_for_worker(client, task_id, "task", "latest_input_seq", 3)
        pending = (await client.get(inbox_url)).raise_for_status().json()
        assert [(item["sequence"], item["source"], item["content"], item["status"]) for item in pending] == [
            (1, "task_api", "task follow-up", "pending"),
            (2, "run_input", "new requirement", "pending"),
            (3, "worker_chat", "final instruction", "pending"),
        ]
        assert (await client.get(inbox_url, params={"after": 1, "limit": 1})).raise_for_status().json() == pending[1:2]
        assert (await client.get(f"{url}/missing-task/inputs")).status_code == 404
    finally:
        state.release_worker.set()
        (await direct).raise_for_status()
    result = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    final_run = result["execution"]["run_id"]
    assert final_run != run and result["task"]["result_ref"] == f"{thread_url}/runs/{final_run}/messages"
    assert (await direct).raise_for_status().json()["run_id"] == final_run
    assert (await runs.get_state(thread_id=thread))["values"]["messages"][-1]["content"] == "answer:final instruction"
    assert (await client.get(f"{thread_url}/inputs")).json()["items"][0]["run_id"] == final_run
    admitted = (await client.get(inbox_url)).raise_for_status().json()
    assert [(item["run_id"], item["status"]) for item in admitted] == [(final_run, "admitted")] * 3
    artifact_list = f"{url}/{task_id}/artifacts"
    artifacts = (await client.get(artifact_list)).raise_for_status().json()
    expected_versions = [(run, 1, b"original report")]
    if followup_report:
        expected_versions.append((final_run, 2, followup_report))
    assert [(item["run_id"], item["turn"]) for item in artifacts] == [(producer, turn) for producer, turn, _ in expected_versions]
    assert {item["source_path"] for item in artifacts} == {"/mnt/user-data/outputs/report.txt"}
    assert len({item["url"] for item in artifacts}) == len(expected_versions)
    assert result["execution"]["artifacts"] == (artifacts[1:] if followup_report else [])
    assert (await client.get(artifact_list, params={"limit": 1, "offset": 1})).raise_for_status().json() == artifacts[1:]
    assert (await client.get(f"{url}/missing-task/artifacts")).status_code == 404
    await asyncio.to_thread((get_paths().sandbox_outputs_dir(thread, user_id=owner) / "report.txt").unlink)
    for artifact, (_, _, content) in zip(artifacts, expected_versions, strict=True):
        assert (await client.get(artifact["url"])).raise_for_status().content == content
    with pytest.raises(TaskNotFound):
        await state.coordination_workers.repo.read_artifact("another-user", task_id, artifacts[0]["id"])


@pytest.mark.asyncio
async def test_coordinator_recovers_its_decision_and_runs_dependent_workers(worker_gateway, monkeypatch):
    import asyncio
    from uuid import uuid4

    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, LLMResult
    from sqlalchemy import text

    client, runs, state, entered, owner = worker_gateway

    async def echo_model(prompt, runtime):
        journal = runtime.context["__run_journal"]
        answer = f"answer:{prompt}"
        content = answer
        if prompt == "wait":
            content = [{"type": "reasoning", "text": "structured reasoning"}, {"type": "text", "text": f"<think>{'private reasoning ' * 300}</think>{answer}"}]
        result = LLMResult(generations=[[ChatGeneration(message=AIMessage(content=content))]])
        journal.on_llm_end(result, run_id=uuid4())

    state.present_worker_report = echo_model
    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(
        side_effect=[
            AIMessage(content="", tool_calls=[{"name": "inspect_task", "id": "inspect", "args": {}}]),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "submit_task_decision",
                        "id": "decision",
                        "args": {
                            "tasks": [
                                {"key": "research", "objective": "wait"},
                                {"key": "report", "objective": "Write the report", "depends_on": ["research"]},
                            ]
                        },
                    }
                ],
            ),
        ]
    )
    monkeypatch.setattr("app.gateway.coordinator_agent.create_chat_model", lambda **_: model)
    url = "/api/coordination/tasks"
    settings = {"recursion_limit": 400, "thinking_enabled": True, "is_plan_mode": False}
    body = {"request_id": "plan", "coordinator": True, "objective": "Research and write a report", "run": settings}
    first = (await client.post(url, json=body)).raise_for_status().json()
    task_id = first["task"]["id"]
    planner_run = first["execution"]["run_id"]
    assert first["task"]["run_settings"] == body["run"]
    assert (await client.post(url, json=body)).raise_for_status().json()["execution"]["run_id"] == planner_run
    assert (await client.post(url, json={**body, "coordinator": False})).status_code == 409
    assert (await client.post(url, json={**body, "run": {"recursion_limit": 401}})).status_code == 409
    async with asyncio.timeout(8):
        if (driver := state.coordination_workers._drivers.get((owner, task_id))) is not None:
            # Shield the driver so the outer timeout cannot cancel its SQLite
            # query mid-transaction and leave the writer lock held.
            await asyncio.shield(driver)
        assert (await runs.get(thread_id=first["assignment"]["thread_id"], run_id=planner_run)).status == "success"
    planned = (await client.get(f"{url}/{task_id}")).raise_for_status().json()
    research = next(child for child in planned["children"] if child["objective"] == "wait")
    report = next(child for child in planned["children"] if child["id"] != research["id"])
    assert report["depends_on"] == [research["id"]]
    assert report["status"] == research["status"] == "queued"
    assert report["run_settings"] == research["run_settings"] == settings

    try:
        # Keep a read transaction open while recovery admits the first worker.
        async with state.coordination_workers.repo._sessions() as reader:
            await reader.execute(text("BEGIN"))
            assert await reader.scalar(text("SELECT id FROM coord_tasks WHERE id = :task_id"), {"task_id": task_id}) == task_id
            await _restart_coordination(state)
            state.coordination_workers.start_recovery()
            await asyncio.wait_for(entered.wait(), 8)
        waiting = (await client.get(f"{url}/{report['id']}")).raise_for_status().json()
        assert waiting["execution"] is None
    finally:
        state.release_worker.set()
    final = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert {child["id"] for child in final["children"] if child["status"] == "succeeded"} == {research["id"], report["id"]}
    assert final["execution"]["run_id"] == planner_run
    assert state.observed_worker_settings == [(400, True, False)] * 2
    finished_report = (await client.get(f"{url}/{report['id']}")).raise_for_status().json()
    messages = (await client.get(finished_report["task"]["result_ref"])).raise_for_status().json()
    assert any("answer:wait" in str(message["content"]) for message in messages["data"])
    assert all("reasoning" not in str(message["content"]) for message in messages["data"])
    assert model.bind_tools.return_value.ainvoke.await_count == 2
    assert [tool.name for tool in model.bind_tools.call_args.args[0]] == ["submit_task_decision"]


@pytest.mark.asyncio
async def test_coordinator_replans_after_restart_before_submission(worker_gateway, monkeypatch):
    import asyncio

    from langchain_core.messages import AIMessage, HumanMessage

    client, _, state, _, _ = worker_gateway
    planning, release = asyncio.Event(), asyncio.Event()

    async def plan(_messages):
        if not planning.is_set():
            planning.set()
            await release.wait()
        return AIMessage(content="", tool_calls=[{"name": "submit_task_decision", "id": "decision", "args": {"tasks": [{"key": "draft", "objective": "Write a draft"}]}}])

    model = Mock()
    invoke = model.bind_tools.return_value.ainvoke = AsyncMock(side_effect=plan)
    monkeypatch.setattr("app.gateway.coordinator_agent.create_chat_model", lambda **_: model)
    monkeypatch.setattr("app.gateway.coordination_workers.RECOVERY_INTERVAL", 0.1)
    url = "/api/coordination/tasks"
    first = (await client.post(url, json={"request_id": "restart", "coordinator": True, "objective": "Write a draft"})).raise_for_status().json()
    task_id = first["task"]["id"]
    try:
        await asyncio.wait_for(planning.wait(), 8)
        assert (await client.get(f"{url}/{task_id}")).raise_for_status().json()["children"] == []
        await _restart_coordination(state)
        state.coordination_workers.start_recovery()
        final = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    finally:
        release.set()
    assert final["execution"]["run_id"] != first["execution"]["run_id"]
    assert [(task["objective"], task["status"]) for task in final["children"]] == [("Write a draft", "succeeded")]
    assert invoke.await_count == 2
    original, replayed = ([message for message in attempt.args[0] if isinstance(message, HumanMessage)] for attempt in invoke.await_args_list)
    assert len(original) == len(replayed) == 1
    assert original[0].id and replayed[0].id == original[0].id
    assert original[0].content == replayed[0].content == "Write a draft"


@pytest.mark.asyncio
async def test_coordinator_redacts_user_text_in_both_planning_calls(worker_gateway, monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage

    from deerflow.agents.middlewares.pii_redaction_middleware import redact_text
    from deerflow.config.app_config import get_app_config, set_app_config
    from deerflow.config.pii_redaction_config import PiiRedactionConfig

    client, runs, _, _, _ = worker_gateway
    pii = PiiRedactionConfig(enabled=True, token_secret="synthetic fixture only for tests")
    set_app_config(get_app_config().model_copy(update={"pii_redaction": pii}))
    objective = "Check the synthetic record for demo@example.test"
    redacted = redact_text(objective, pii)
    assert redacted != objective
    model = Mock()
    invoke = model.bind_tools.return_value.ainvoke = AsyncMock(
        side_effect=[
            AIMessage(content="", tool_calls=[{"name": "inspect_task", "id": "inspect", "args": {}}]),
            AIMessage(content="", tool_calls=[{"name": "submit_task_decision", "id": "decision", "args": {"tasks": [{"key": "draft", "objective": "Write a draft"}]}}]),
        ]
    )
    monkeypatch.setattr("app.gateway.coordinator_agent.create_chat_model", lambda **_: model)
    root = (await client.post("/api/coordination/tasks", json={"request_id": "pii", "coordinator": True, "objective": objective})).raise_for_status().json()
    record = await runs.wait(thread_id=root["assignment"]["thread_id"], run_id=root["execution"]["run_id"], timeout=8)
    assert record.status == "success"
    assert root["task"]["objective"] == objective
    assert [[msg.content for msg in attempt.args[0] if isinstance(msg, HumanMessage)] for attempt in invoke.await_args_list] == [[redacted], [redacted]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "inspect_first", "recovery_expected", "expected_calls"),
    [
        ("rate-limit", False, True, 2),
        ("missing-tool-call", False, True, 2),
        ("invalid-arguments", True, True, 3),
        ("rate-limit", False, False, 2),
        ("invalid-credentials", False, False, 1),
    ],
)
async def test_coordinator_bounds_retries_before_committing_a_decision(worker_gateway, monkeypatch, failure, inspect_first, recovery_expected, expected_calls):
    import httpx
    from langchain_core.messages import AIMessage
    from openai import AuthenticationError, RateLimitError

    client, runs, state, _, _ = worker_gateway
    request = httpx.Request("POST", "https://provider.example.test/v1/chat/completions")
    failure_outcomes = {
        "rate-limit": RateLimitError("Rate limited", response=httpx.Response(429, request=request), body=None),
        "missing-tool-call": AIMessage(content="Plan without a tool call."),
        "invalid-arguments": AIMessage(content="", tool_calls=[{"name": "submit_task_decision", "id": "empty", "args": {"tasks": []}}]),
        "invalid-credentials": AuthenticationError("Invalid credentials", response=httpx.Response(401, request=request), body=None),
    }
    decision = AIMessage(content="", tool_calls=[{"name": "submit_task_decision", "id": "decision", "args": {"tasks": [{"key": "draft", "objective": "Write a draft"}]}}])
    bad_result = failure_outcomes[failure]
    responses = [AIMessage(content="", tool_calls=[{"name": "inspect_task", "id": "inspect", "args": {}}])] if inspect_first else []
    responses.extend([bad_result, decision if recovery_expected or failure == "invalid-credentials" else bad_result])
    model = Mock()
    invoke = model.bind_tools.return_value.ainvoke = AsyncMock(side_effect=responses)
    monkeypatch.setattr("app.gateway.coordinator_agent.create_chat_model", lambda **_: model)
    monkeypatch.setattr("app.gateway.coordination_workers.RECOVERY_INTERVAL", 0.1)
    state.coordination_workers.start_recovery()
    url = "/api/coordination/tasks"
    started = (await client.post(url, json={"request_id": "pre-commit-error", "coordinator": True, "objective": "Write a draft"})).raise_for_status().json()
    planner_run = started["execution"]["run_id"]
    planner = await runs.wait(thread_id=started["assignment"]["thread_id"], run_id=planner_run, timeout=8)
    assert planner.status == ("success" if recovery_expected else "error")
    terminal_status = "succeeded" if recovery_expected else "failed"
    final = await _wait_for_worker(client, started["task"]["id"], "task", "status", terminal_status)
    assert final["execution"]["run_id"] == planner_run
    assert [(child["objective"], child["status"]) for child in final["children"]] == ([("Write a draft", "succeeded")] if recovery_expected else [])
    assert invoke.await_count == expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
async def test_coordinator_does_not_admit_dependents_of_unsuccessful_prerequisite(worker_gateway, monkeypatch, outcome):
    import asyncio

    from langchain_core.messages import AIMessage

    client, _, state, _, _ = worker_gateway
    started, release = asyncio.Event(), asyncio.Event()

    async def research(prompt, runtime):
        assert prompt == "Find sources"
        started.set()
        await release.wait()
        if outcome == "failed":
            raise RuntimeError("source unavailable")

    state.present_worker_report = research
    model = Mock()
    tasks = [
        {"key": "research", "objective": "Find sources"},
        {"key": "report", "objective": "Write the report", "depends_on": ["research"]},
        {"key": "summary", "objective": "Summarize the report", "depends_on": ["report"]},
    ]
    model.bind_tools.return_value.ainvoke = AsyncMock(return_value=AIMessage(content="", tool_calls=[{"name": "submit_task_decision", "id": "decision", "args": {"tasks": tasks}}]))
    monkeypatch.setattr("app.gateway.coordinator_agent.create_chat_model", lambda **_: model)
    monkeypatch.setattr("app.gateway.coordination_workers.RECOVERY_INTERVAL", 0.1)
    state.coordination_workers.start_recovery()
    url = "/api/coordination/tasks"
    root = (await client.post(url, json={"request_id": "plan", "coordinator": True, "objective": "Research and write a report"})).raise_for_status().json()
    task_id = root["task"]["id"]
    try:
        await asyncio.wait_for(started.wait(), 8)
        view = (await client.get(f"{url}/{task_id}")).raise_for_status().json()
        prerequisite = next(task for task in view["children"] if task["objective"] == "Find sources")
        if outcome == "cancelled":
            (await client.post(f"{url}/{prerequisite['id']}/cancel", json={"expected_revision": prerequisite["revision"]})).raise_for_status()
    finally:
        release.set()
    final = await _wait_for_worker(client, task_id, "task", "status", "failed")
    assert len(final["children"]) == 3
    for task in final["children"]:
        if task["id"] == prerequisite["id"]:
            assert task["status"] == outcome
        else:
            assert task["status"] == "failed"
            child = (await client.get(f"{url}/{task['id']}")).raise_for_status().json()
            assert child["execution"] is None


@pytest.mark.asyncio
async def test_managed_worker_reuses_saved_run_settings_for_followups(worker_gateway):
    import asyncio

    client, _, state, entered, _ = worker_gateway
    url = "/api/coordination/tasks"
    settings = {"recursion_limit": 400, "thinking_enabled": True, "is_plan_mode": False}
    body = {"request_id": "dispatch", "objective": "wait", "run": settings}
    first = (await client.post(url, json=body)).raise_for_status().json()
    task_id = first["task"]["id"]
    try:
        await asyncio.wait_for(entered.wait(), 10)
        assert first["task"]["run_settings"] == settings
        assert (await client.post(url, json=body)).raise_for_status().json() == first
        assert (await client.post(url, json={**body, "run": {**settings, "is_plan_mode": True}})).status_code == 409
        (await client.post(f"{url}/{task_id}/inputs", json={"request_id": "follow-up", "content": "Review the results"})).raise_for_status()
    finally:
        state.release_worker.set()

    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert finished["execution"]["turn"] == 2
    assert state.observed_worker_settings == [(400, True, False)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [{"recursion_limit": 0}, {"recursion_limit": True}, {"thinking_enabled": "false"}, {"user_id": "another-user"}, {"subagent_enabled": False}])
async def test_managed_worker_rejects_invalid_run_settings(worker_gateway, settings):
    client, _, _, _, _ = worker_gateway
    response = await client.post("/api/coordination/tasks", json={"request_id": "invalid", "objective": "Review", "run": settings})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][:2] == ["body", "run"]


@pytest.mark.asyncio
async def test_managed_worker_create_retry_returns_task_after_grant_expires(worker_gateway, monkeypatch):
    import asyncio

    client, _, state, entered, owner = worker_gateway
    url = "/api/coordination/tasks"
    body = {"request_id": "create-replay", "objective": "wait"}
    first = (await client.post(url, json=body)).raise_for_status().json()
    assert first["task"]["run_settings"] is None
    assert (await client.post(url, json={**body, "run": {}})).raise_for_status().json() == first
    task_id = first["task"]["id"]
    await asyncio.wait_for(entered.wait(), 10)
    try:
        await _expire_grant(state.coordination_workers, task_id)
        detail = (await client.get(f"{url}/{task_id}")).raise_for_status().json()
        replay = (await client.post(url, json=body)).raise_for_status().json()
        assert replay == detail
        assert replay["authorization_required"] is True
        assert replay["execution"]["run_id"] == first["execution"]["run_id"]
        assert (await client.post(url, json={**body, "objective": "changed"})).status_code == 409
        assert (await client.post(url, json={**body, "assistant_id": "different"})).status_code == 409
    finally:
        state.release_worker.set()


@pytest.mark.asyncio
async def test_managed_worker_replays_accepted_inputs_after_grant_expires(worker_gateway, monkeypatch):
    import asyncio

    client, _, state, entered, owner = worker_gateway
    tasks = "/api/coordination/tasks"
    first = (await client.post(tasks, json={"request_id": "receipt-replay", "objective": "wait"})).raise_for_status().json()
    task_id, thread_id, run_id = first["task"]["id"], first["assignment"]["thread_id"], first["execution"]["run_id"]
    inputs = [
        (f"{tasks}/{task_id}/inputs", "content", {"request_id": "follow-up", "content": "Task follow-up"}),
        (f"/api/threads/{thread_id}/runs/{run_id}/inputs", "text", {"request_id": "follow-up", "mode": "queue", "text": "Run follow-up"}),
    ]
    await asyncio.wait_for(entered.wait(), 10)
    try:
        receipts = [(await client.post(path, json=payload)).raise_for_status().json() for path, _, payload in inputs]
    finally:
        state.release_worker.set()
    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    workers = state.coordination_workers
    await _expire_grant(workers, task_id)
    wake = Mock(side_effect=AssertionError("receipt replay must not wake a Worker"))
    monkeypatch.setattr(workers, "watch", wake)

    for (path, text_field, payload), receipt in zip(inputs, receipts, strict=True):
        assert (await client.post(path, json=payload)).raise_for_status().json() == receipt
        assert (await client.post(path, json={**payload, text_field: "changed"})).status_code == 409
        assert (await client.post(path, json={**payload, "request_id": "new"})).status_code == 403
    wake.assert_not_called()
    assert (await client.get(f"{tasks}/{task_id}")).raise_for_status().json() == finished


@pytest.mark.asyncio
async def test_managed_worker_replays_legacy_task_input_without_grant(worker_gateway):
    from hashlib import sha256

    client, _, state, _, owner = worker_gateway
    repo = state.coordination_workers.repo
    task = await repo.create(owner, request_id="old-task", objective="Review")
    payload = {"request_id": "old-input", "content": "Check the report"}
    receipt = await repo.append_input(owner, task["id"], request_id="input:" + sha256(b"old-input").hexdigest(), content=payload["content"])
    url = f"/api/coordination/tasks/{task['id']}/inputs"
    assert (await client.post(url, json=payload)).raise_for_status().json() == receipt
    assert (await client.post(url, json={**payload, "request_id": "new"})).status_code == 403


@pytest.mark.asyncio
async def test_managed_worker_requires_explicit_resume_and_fences_cancellation(worker_gateway):
    import asyncio

    client, runs, state, entered, _ = worker_gateway
    url = "/api/coordination/tasks"
    settings = {"recursion_limit": 240, "thinking_enabled": False, "is_plan_mode": True}
    paused = (await client.post(url, json={"request_id": "pause", "objective": "approve", "run": settings})).raise_for_status().json()
    task_id = paused["task"]["id"]
    await _wait_for_worker(client, task_id, "execution", "status", "waiting_for_input")
    target = f"/api/threads/{paused['assignment']['thread_id']}/runs"
    reply = {"json": {"command": {"resume": "confirmed"}, "config": {"recursion_limit": 25}, "context": {"is_plan_mode": False}}, "headers": {"Idempotency-Key": "reply"}}
    answered = (await client.post(target, **reply)).raise_for_status().json()
    result = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert result["task"]["result_ref"].endswith(f"/{answered['run_id']}/messages")
    assert (await client.post(target, **reply)).raise_for_status().json()["run_id"] == answered["run_id"]
    assert state.observed_worker_settings == [(240, False, True)] * 2

    other = (await client.post(url, json={"request_id": "cancel", "objective": "wait"})).raise_for_status().json()
    await asyncio.wait_for(entered.wait(), 10)
    task_id, thread = other["task"]["id"], other["assignment"]["thread_id"]
    cancelled = (await client.post(f"{url}/{task_id}/cancel", json={"expected_revision": other["task"]["revision"]})).raise_for_status().json()
    assert cancelled["status"] == "cancelled"
    assert (await runs.get(thread_id=thread, run_id=other["execution"]["run_id"])).status == "interrupted"
    assert (await client.post(f"/api/threads/{thread}/runs", json={"input": {"messages": [{"role": "user", "content": "too late"}]}})).status_code == 409


@pytest.mark.asyncio
async def test_managed_worker_cancel_returns_cancelling_and_finishes_in_background(worker_gateway, monkeypatch):
    import asyncio

    from app.gateway import coordination_workers

    client, runs, _, entered, _ = worker_gateway
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    request_stop = type(runs).cancel

    async def paused_stop(self, *, thread_id, run_id):
        calls.append(run_id)
        started.set()
        await release.wait()
        if len(calls) == 1:
            raise AgentRunError(503, "Run is temporarily unavailable")
        await request_stop(self, thread_id=thread_id, run_id=run_id)

    monkeypatch.setattr(type(runs), "cancel", paused_stop)
    monkeypatch.setattr(coordination_workers, "CANCEL_RESPONSE_TIMEOUT", 0.05, raising=False)
    url = "/api/coordination/tasks"
    first = (await client.post(url, json={"objective": "wait", "request_id": "background-cancel"})).raise_for_status().json()
    task_id, run_id = first["task"]["id"], first["execution"]["run_id"]
    await asyncio.wait_for(entered.wait(), 10)
    cancel_url, body = f"{url}/{task_id}/cancel", {"expected_revision": first["task"]["revision"]}
    pending = asyncio.create_task(client.post(cancel_url, json=body))
    try:
        await asyncio.wait_for(started.wait(), 5)
        done, _ = await asyncio.wait({pending}, timeout=3)
        assert pending in done, "Cancellation response waited for the blocked run"
        response = pending.result()
        assert response.status_code == 202 and response.json()["status"] == "cancelling"
        assert (await client.post(cancel_url, json=body)).json()["status"] == "cancelling"
        assert calls == [run_id]
        assert (await client.post(f"{url}/{task_id}/inputs", json={"request_id": "late", "content": "too late"})).status_code == 409
    finally:
        release.set()
        await pending
    final = await _wait_for_worker(client, task_id, "task", "status", "cancelled")
    assert calls == [run_id, run_id]
    assert final["execution"]["status"] == "cancelled"
    assert (await runs.get(thread_id=first["assignment"]["thread_id"], run_id=run_id)).status == "interrupted"


async def _restart_coordination(state):
    from app.gateway.coordination_workers import CoordinationWorkers
    from deerflow.runtime import RunManager

    previous = state.coordination_workers
    await previous.close()
    await state.run_manager.shutdown()
    state.agent_runs_host.close()
    host = GatewayAgentRunsHost(state.agent_runs_host.app, load_user=state.agent_runs_host.load_user)
    state.agent_runs_host = host
    state.run_manager = RunManager(store=state.run_store)
    state.coordination_workers = CoordinationWorkers(previous.repo, host, previous._connections)
    await state.coordination_workers.recover_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_outcome", ["completed", "shutdown", "cancel-takeover", "orphan-no-checkpoint"])
async def test_managed_worker_restart_reconciles_the_persisted_task(worker_gateway, tmp_path, previous_outcome):
    import asyncio

    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    from deerflow.config.app_config import get_app_config
    from deerflow.runtime import ORPHAN_RECOVERY_STOP_REASON
    from deerflow.runtime.runs.manager import STARTUP_ORPHAN_RECOVERY_ERROR

    client, runs, state, entered, _ = worker_gateway
    limit = get_app_config().max_recursion_limit
    settings = {"recursion_limit": limit + 100, "thinking_enabled": False, "is_plan_mode": True}
    path = str(tmp_path / "checkpoints.sqlite")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        if previous_outcome != "orphan-no-checkpoint":
            state.checkpointer = saver
        first = (await client.post("/api/coordination/tasks", json={"objective": "wait", "request_id": "restart", "run": settings})).raise_for_status().json()
        task_id, run_id, thread = first["task"]["id"], first["execution"]["run_id"], first["assignment"]["thread_id"]
        await asyncio.wait_for(entered.wait(), 10)
        await state.coordination_workers.close()
        if previous_outcome == "completed":
            state.release_worker.set()
            assert (await runs.wait_coordination_worker(thread_id=thread, run_id=run_id)).status == "success"
        await state.run_manager.shutdown()
        if previous_outcome == "cancel-takeover":
            await state.run_store.update_status(run_id, "error", error="Run reclaimed by worker during cancellation", stop_reason=ORPHAN_RECOVERY_STOP_REASON)
        elif previous_outcome == "orphan-no-checkpoint":
            await state.run_store.update_status(run_id, "error", error=STARTUP_ORPHAN_RECOVERY_ERROR, stop_reason=ORPHAN_RECOVERY_STOP_REASON)
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        state.checkpointer = saver
        await _restart_coordination(state)
        state.release_worker.set()
        finished = await _wait_for_worker(client, task_id, "task", "status", "failed" if previous_outcome in ("cancel-takeover", "orphan-no-checkpoint") else "succeeded")
    assert finished["assignment"]["thread_id"] == thread
    assert finished["execution"]["turn"] == (2 if previous_outcome == "shutdown" else 1)
    assert state.observed_worker_settings == [(limit, False, True)] * finished["execution"]["turn"]
    assert finished["task"]["run_settings"] == settings
    assert (finished["execution"]["run_id"] != run_id) is (previous_outcome == "shutdown")
    if previous_outcome == "orphan-no-checkpoint":
        assert finished["execution"]["status"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["runs:create", "threads:write", "revoked"])
async def test_managed_worker_admission_waits_for_restored_authorization(worker_gateway, monkeypatch, denial):
    client, runs, state, _, owner = worker_gateway
    service = state.coordination_workers
    task = await service.repo.create(owner, request_id="pending-admission", objective="continue")
    task_id = task["id"]
    grant = await service._new_grant(runs.capture_authority())
    turn = await service.repo.prepare(owner, task_id, "lead_agent", initial_grant=grant)
    authorized, grant_id = await service.authority(owner, task_id)
    permissions = grant["authority"]["permissions"]
    policy = AsyncMock(return_value=[permission for permission in permissions if permission != denial])
    monkeypatch.setattr("app.gateway.extension_agent_runs.resolve_route_permissions", policy)
    if denial == "revoked":
        await service.repo.set_grant(owner, task_id, None)

    driver = service.watch(authorized, owner, task_id, grant_id)
    with pytest.raises(AgentRunError) as exc:
        await driver
    assert exc.value.status_code == 403
    url = f"/api/coordination/tasks/{task_id}"
    view = (await client.get(url)).raise_for_status().json()
    assert view["execution"]["id"] == turn[1]["id"]
    assert view["execution"]["run_id"] is None
    assert view["task"]["status"] == "running"
    assert view["execution"]["status"] == "admitting"
    assert view["authorization_required"] is True
    retry = await client.post("/api/coordination/tasks", json={"request_id": "pending-admission", "objective": "continue"})
    assert retry.status_code == 403
    await service.recover_once()
    assert (owner, task_id) not in service._drivers

    policy.return_value = permissions
    if denial == "revoked":
        assert (await client.put(f"{url}/authorization")).raise_for_status().json()["authorization_required"] is False
    else:
        assert (await service.repo.grant(owner, task_id))["id"] == grant_id
    await service.recover_once()
    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert finished["authorization_required"] is False
    assert finished["execution"]["id"] == turn[1]["id"]


@pytest.mark.asyncio
async def test_managed_worker_restart_finishes_a_previously_fenced_cancellation(worker_gateway):
    import asyncio

    client, _, state, entered, owner = worker_gateway
    first = (await client.post("/api/coordination/tasks", json={"objective": "wait", "request_id": "restart-cancel"})).raise_for_status().json()
    task_id = first["task"]["id"]
    await asyncio.wait_for(entered.wait(), 10)
    await state.coordination_workers.repo.request_cancel(owner, task_id, expected_revision=first["task"]["revision"])
    await _restart_coordination(state)
    finished = await _wait_for_worker(client, task_id, "task", "status", "cancelled")
    assert finished["execution"]["run_id"] == first["execution"]["run_id"]
    assert finished["execution"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_bound_channel_grant_is_invalid_after_reconnect_and_owner_can_reauthorize(worker_gateway):
    import asyncio

    from app.channels.message_bus import InboundMessage

    client, _, state, entered, owner = worker_gateway
    service = state.coordination_workers
    binding = {"owner_user_id": owner, "provider": "telegram", "external_account_id": "sender"}
    connection = await service._connections.upsert_connection(**binding)
    message = InboundMessage(channel_name="telegram", chat_id="chat", user_id="sender", text="wait", connection_id=connection["id"], owner_user_id=owner)
    first = await service.dispatch_bound_channel(message, request_id="event", objective="wait")
    task_id = first["task"]["id"]
    assert (await service.dispatch_bound_channel(message, request_id="event", objective="wait"))["execution"]["run_id"] == first["execution"]["run_id"]
    await asyncio.wait_for(entered.wait(), 10)
    await service._connections.disconnect_connection(connection_id=connection["id"], owner_user_id=owner)
    with pytest.raises(AgentRunError, match="no longer bound"):
        await service.dispatch_bound_channel(message, request_id="another-event", objective="wait")
    await service._connections.upsert_connection(**binding)
    url = f"/api/coordination/tasks/{task_id}"
    assert (await client.get(url)).json()["authorization_required"] is True
    assert (await client.post(f"{url}/inputs", json={"request_id": "new", "content": "retry"})).status_code == 403
    assert (await client.put(f"{url}/authorization")).raise_for_status().json()["authorization_required"] is False
    assert (await client.delete(f"{url}/authorization")).status_code == 204
    assert (await client.get(url)).json()["authorization_required"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delivery",
    [
        "retry",
        "rebind",
        "mute",
        "muted-at-settlement",
        "mute-reenable-during-binding-lookup",
        "preference-unavailable-after-binding-lookup",
        "mute-reenable-during-artifact-read",
        "mute-reenable-during-upload",
        "upload-transport-down",
        "upload-rejected",
    ],
)
async def test_feishu_private_task_receipt_and_proactive_delivery(worker_gateway, monkeypatch, tmp_path, delivery):
    import asyncio
    import json
    import threading
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    import lark_oapi as lark
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, LLMResult
    from langgraph.types import Command
    from lark_oapi.api.im import v1
    from requests.exceptions import Timeout as RequestsTimeout
    from sqlalchemy import select

    from app.channels.feishu import FeishuChannel
    from app.channels.service import ChannelService
    from app.channels.store import JsonChannelStore
    from app.scheduler.notification_delivery import NotificationDeliveryWorker
    from deerflow.config.paths import get_paths
    from deerflow.persistence.notification_deliveries import NotificationDeliveryRepository
    from deerflow.persistence.notification_deliveries.model import NotificationDeliveryRow
    from deerflow.persistence.user.im_notifications import DISABLED_BY_OWNER, ImNotificationPreferencesRepository

    client, _, state, entered, owner = worker_gateway
    tasks = state.coordination_workers
    connections = tasks._connections
    binding = dict(owner_user_id=owner, provider="feishu", external_account_id="ou_test", workspace_id="oc_private", metadata={"chat_id": "oc_private", "chat_type": "p2p"})
    connection = await connections.upsert_connection(**binding)
    sessions = connections.session_factory
    preferences = ImNotificationPreferencesRepository(sessions)
    outbox = NotificationDeliveryRepository(sessions)
    channels = ChannelService(connection_repo=connections, require_bound_identity=True, store=JsonChannelStore(tmp_path / "im.json"), dispatch_coordination_task=tasks.dispatch_bound_channel)
    channel = FeishuChannel(channels.bus, {"connection_repo": connections})
    channel._main_loop = loop = asyncio.get_running_loop()
    channel._running = True
    channel._thread = Mock()
    channel._open_threadsafe_future_intake()
    channel._api_client = lark.Client.builder().app_id(f"cli_{uuid4().hex}").app_secret("synthetic-test-value").build()
    for name in ("CreateMessage", "ReplyMessage", "PatchMessage", "CreateMessageReaction", "CreateFile"):
        for suffix in ("Request", "RequestBody"):
            setattr(channel, f"_{name}{suffix}", getattr(v1, f"{name}{suffix}"))
    channel._Emoji = v1.Emoji
    channels.bus.subscribe_outbound(channel._on_outbound)

    sent, uploads, receipts = [], [], asyncio.Queue()
    loop_thread = threading.get_ident()
    rejected = delivery != "retry"
    upload_failure = delivery if delivery in ("upload-transport-down", "upload-rejected") else None

    def transport(method, url, *, data, params, **kwargs):
        nonlocal rejected
        assert threading.get_ident() != loop_thread
        payload = {}
        code = 0
        if url.endswith("/tenant_access_token/internal"):
            return SimpleNamespace(status_code=200, headers={}, content=b'{"code":0,"tenant_access_token":"test-token","expire":7200}')
        if url.endswith("/files"):
            uploads.append(data.to_string())
            if upload_failure == "upload-transport-down":
                raise RequestsTimeout("Feishu upload temporarily unavailable")
            if upload_failure == "upload-rejected":
                code = 230020
            payload = {"file_key": f"file-{len(uploads)}"}
        elif url.endswith("/messages") and (body := json.loads(data)).get("uuid"):
            assert params == [("receive_id_type", "chat_id")]
            sent.append(body)
            if body["msg_type"] == "file" and not rejected:
                rejected = True
                code = 230020
        elif url.endswith(("/reply", "/messages")) or method == "PATCH":
            body = json.loads(data)
            text = "\n".join(element.get("content", "") for element in json.loads(body["content"])["elements"])
            if text.startswith("Task ID: "):
                loop.call_soon_threadsafe(receipts.put_nowait, text)
            payload = {"message_id": "om_ack"}
        return SimpleNamespace(status_code=200, headers={}, content=json.dumps({"code": code, "msg": "test", "data": payload}).encode())

    monkeypatch.setattr("lark_oapi.core.http.transport.requests.request", transport)

    async def produce(prompt, runtime):
        outputs = get_paths().sandbox_outputs_dir(runtime.context["thread_id"], user_id=owner)
        await asyncio.to_thread(outputs.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread((outputs / "report.txt").write_bytes, f"artifact:{prompt}".encode())
        journal = runtime.context["__run_journal"]
        journal._remember_current_run_tool_calls(AIMessage(content="", tool_calls=[{"id": "present", "name": "present_files", "args": {}}]), caller="lead_agent")
        journal.on_tool_end(Command(update={"artifacts": ["/mnt/user-data/outputs/report.txt"], "messages": [ToolMessage("Presented", tool_call_id="present")]}), run_id=uuid4())
        journal.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage(content=f"<think>private reasoning</think>Result: {prompt}"))]]), run_id=uuid4())

    state.present_worker_report = produce
    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(
        return_value=AIMessage(content="", tool_calls=[{"name": "submit_task_decision", "id": "plan", "args": {"tasks": [{"key": "one", "objective": "wait"}, {"key": "two", "objective": "finish"}]}}])
    )
    monkeypatch.setattr("app.gateway.coordinator_agent.create_chat_model", lambda **_: model)
    monkeypatch.setattr("app.gateway.coordination_workers.RECOVERY_INTERVAL", 0.05)

    message = SimpleNamespace(chat_id="oc_private", message_id="om_start", chat_type="p2p", message_type="text", content=json.dumps({"text": "/task start Write a report"}))
    event = SimpleNamespace(event=SimpleNamespace(message=message, sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_test"))))

    binding_lookups = 0

    async def lookup_bindings(user_id):
        nonlocal binding_lookups
        bindings = await connections.list_connections(user_id)
        binding_lookups += 1
        if delivery == "mute-reenable-during-binding-lookup" and binding_lookups == 2:
            await preferences.patch(owner, {"feishu": False})
            # Reopening restores preferences, but the claimed rows must stay revoked.
            await preferences.patch(owner, {"feishu": True})
        return bindings

    async def resolve_preferences(user_id):
        if delivery == "preference-unavailable-after-binding-lookup" and binding_lookups == 2:
            raise RuntimeError("preference store unavailable")
        return await preferences.get(user_id)

    async def read_artifact(*args):
        artifact = await tasks.repo.read_artifact(*args)
        if delivery == "mute-reenable-during-artifact-read":
            await preferences.patch(owner, {"feishu": False})
            await preferences.patch(owner, {"feishu": True})
        return artifact

    upload_attachment = channel.upload_task_attachment

    async def upload_with_opt_out(**kwargs):
        key = await upload_attachment(**kwargs)
        await preferences.patch(owner, {"feishu": False})
        await preferences.patch(owner, {"feishu": True})
        return key

    if delivery == "mute-reenable-during-upload":
        monkeypatch.setattr(channel, "upload_task_attachment", upload_with_opt_out)

    def worker():
        return NotificationDeliveryWorker(
            delivery_repo=outbox,
            resolve_channel=lambda _: channel,
            resolve_connections=lookup_bindings,
            resolve_notification_preferences=resolve_preferences,
            read_coordination_artifact=read_artifact,
        )

    await channels.manager.start()
    tasks.start_recovery()
    try:
        await asyncio.to_thread(channel._on_message, event)
        ack = await asyncio.wait_for(receipts.get(), 5)
        task_id = ack.splitlines()[0].removeprefix("Task ID: ")
        await asyncio.wait_for(entered.wait(), 5)
        await worker().run_once(now=datetime.now(UTC))
        assert sent == uploads == []
        if delivery == "muted-at-settlement":
            await preferences.patch(owner, {"feishu": False})
        state.release_worker.set()
        final = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
        assert "channel_origin" not in final["task"]
        assert len(final["children"]) == 2
        planner = await state.run_store.get(final["execution"]["run_id"], user_id=owner)
        assert planner["metadata"]["deerflow_origin"] == {"kind": "im_channel", "provider": "feishu"}

        if delivery == "rebind":
            await connections.disconnect_connection(connection_id=connection["id"], owner_user_id=owner)
            await connections.upsert_connection(**binding)
        if delivery == "mute":
            await preferences.patch(owner, {"feishu": False})
        if delivery == "muted-at-settlement":
            await preferences.patch(owner, {"feishu": True})
        await worker().run_once(now=datetime.now(UTC))
        async with sessions() as session:
            rows = (await session.scalars(select(NotificationDeliveryRow).filter_by(source_kind="coordination_task").order_by(NotificationDeliveryRow.created_at))).all()
        if upload_failure is not None:
            assert len(uploads) == 2
            assert [message["msg_type"] for message in sent] == ["interactive"]
            assert len(rows) == 3
            counters = (0, 1) if upload_failure == "upload-transport-down" else (1, 0)
            assert [(row.status, row.attempts, row.parked_attempts) for row in rows[1:]] == [("pending", *counters)] * 2
            upload_failure = None
            await worker().run_once(now=datetime.now(UTC) + timedelta(minutes=16))
            assert sorted(message["msg_type"] for message in sent) == ["file", "file", "interactive"]
            return
        if delivery == "preference-unavailable-after-binding-lookup":
            assert [message["msg_type"] for message in sent] == ["file", "file"]
            assert len(rows) == 3
            card = rows[0]
            assert (card.status, card.attempts, card.parked_attempts) == ("pending", 0, 1)
            assert card.last_error == "could not verify notification preference"
            return
        if delivery in ("mute-reenable-during-artifact-read", "mute-reenable-during-upload"):
            assert [message["msg_type"] for message in sent] == ["interactive"]
            assert len(uploads) == (1 if delivery == "mute-reenable-during-upload" else 0)
            assert len(rows) == 3
            assert all((row.status, row.last_error, row.claim_token) == ("failed", DISABLED_BY_OWNER, None) for row in rows[1:])
            return
        if delivery != "retry":
            assert sent == uploads == []
            if delivery == "muted-at-settlement":
                assert rows == []
            else:
                assert len(rows) == 3
                assert all(row.status == "failed" and row.claim_token is None for row in rows)
                if delivery != "rebind":
                    assert all(row.last_error == DISABLED_BY_OWNER for row in rows)
            return

        assert len(rows) == 3
        assert sorted((row.status, row.attempts, row.parked_attempts) for row in rows) == [("pending", 1, 0), ("sent", 0, 0), ("sent", 0, 0)]
        await worker().run_once(now=datetime.now(UTC) + timedelta(minutes=2))
        assert all(body["receive_id"] == "oc_private" for body in sent)
        cards = [body for body in sent if body["msg_type"] == "interactive"]
        files = [body for body in sent if body["msg_type"] == "file"]
        (card,) = cards
        first_attempt, other_file, retry = files
        content = card["content"]
        assert task_id in content and "Result: wait" in content and "Result: finish" in content
        assert "private reasoning" not in content
        assert retry["uuid"] == first_attempt["uuid"] != other_file["uuid"]
        assert len(uploads) == 3 and all(b"report.txt" in upload for upload in uploads)
        assert {text for text in (b"artifact:wait", b"artifact:finish") if any(text in upload for upload in uploads)} == {b"artifact:wait", b"artifact:finish"}
        async with sessions() as session:
            statuses = await session.scalars(select(NotificationDeliveryRow.status).filter_by(source_kind="coordination_task"))
            assert list(statuses) == ["sent"] * 3
    finally:
        state.release_worker.set()
        await channels.manager.stop()


@pytest.mark.asyncio
async def test_managed_worker_completes_after_live_grant_rotation(worker_gateway):
    import asyncio

    client, _, state, entered, _ = worker_gateway
    url = "/api/coordination/tasks"
    first = (await client.post(url, json={"request_id": "live-rotate", "objective": "wait"})).raise_for_status().json()
    task_id = first["task"]["id"]
    await asyncio.wait_for(entered.wait(), 10)
    try:
        rotated = (await client.put(f"{url}/{task_id}/authorization")).raise_for_status().json()
        assert rotated["authorization_required"] is False
        (await client.post(f"{url}/{task_id}/inputs", json={"request_id": "after-rotate", "content": "continue"})).raise_for_status()
    finally:
        state.release_worker.set()
    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert finished["execution"]["turn"] == 2
    assert finished["authorization_required"] is False


@pytest.mark.asyncio
async def test_managed_worker_revoked_before_artifact_capture_waits_for_reauthorization(worker_gateway, monkeypatch):
    import asyncio

    client, runs, state, entered, owner = worker_gateway
    url = "/api/coordination/tasks"
    first = (await client.post(url, json={"request_id": "revoke-artifacts", "objective": "wait"})).raise_for_status().json()
    task_id = first["task"]["id"]
    driver = state.coordination_workers._drivers[(owner, task_id)]
    await asyncio.wait_for(entered.wait(), 10)

    original_artifacts = type(runs).coordination_artifacts
    revoked_once = False

    async def revoke_before_artifacts(self, *, thread_id, run_id):
        nonlocal revoked_once
        if not revoked_once:
            revoked_once = True
            await state.coordination_workers.repo.set_grant(owner, task_id, None)
        return await original_artifacts(self, thread_id=thread_id, run_id=run_id)

    monkeypatch.setattr(type(runs), "coordination_artifacts", revoke_before_artifacts)
    state.release_worker.set()

    with pytest.raises(AgentRunError) as exc:
        await asyncio.wait_for(driver, 10)
    assert exc.value.status_code == 403

    paused = (await client.get(f"{url}/{task_id}")).raise_for_status().json()
    assert paused["task"]["status"] == "running"
    assert paused["execution"]["status"] == "running"
    assert paused["authorization_required"] is True

    state.coordination_workers.start_recovery()
    await asyncio.sleep(0.05)
    assert (await client.put(f"{url}/{task_id}/authorization")).raise_for_status().json()["authorization_required"] is False
    finished = await asyncio.wait_for(_wait_for_worker(client, task_id, "task", "status", "succeeded"), 3.0)
    assert finished["authorization_required"] is False


@pytest.mark.asyncio
async def test_managed_worker_background_cancellation_survives_grant_rotation(worker_gateway, monkeypatch):
    import asyncio

    client, runs, state, entered, owner = worker_gateway
    url = "/api/coordination/tasks"
    first = (await client.post(url, json={"request_id": "cancel-rotate", "objective": "wait"})).raise_for_status().json()
    task_id = first["task"]["id"]
    await asyncio.wait_for(entered.wait(), 10)

    await state.coordination_workers.repo.request_cancel(owner, task_id, expected_revision=first["task"]["revision"])
    await state.coordination_workers.close()

    started, release = asyncio.Event(), asyncio.Event()
    original_cancel = type(runs).cancel

    async def paused_cancel(self, *, thread_id, run_id):
        if not started.is_set():
            started.set()
            await release.wait()
        return await original_cancel(self, thread_id=thread_id, run_id=run_id)

    monkeypatch.setattr(type(runs), "cancel", paused_cancel)
    await state.coordination_workers.recover_once()
    await asyncio.wait_for(started.wait(), 10)
    try:
        assert (await client.put(f"{url}/{task_id}/authorization")).raise_for_status().json()["authorization_required"] is False
    finally:
        release.set()

    finished = await _wait_for_worker(client, task_id, "task", "status", "cancelled")
    assert finished["execution"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_managed_worker_prefers_authority_installed_during_refresh_lookup(worker_gateway, monkeypatch):
    import asyncio

    client, runs, state, entered, _ = worker_gateway
    service = state.coordination_workers
    refresh_started, release_refresh = asyncio.Event(), asyncio.Event()
    original_refresh = service._refresh_rotated_authority
    original_wait = type(runs).wait_coordination_worker
    fail_once = True

    async def fail_wait_once(self, *, thread_id, run_id, timeout=60):
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise AgentRunError(403, "Task authorization was revoked")
        return await original_wait(self, thread_id=thread_id, run_id=run_id, timeout=timeout)

    async def stale_none_refresh(owner, task_id, current_grant_id, *, cancelling=False):
        if not refresh_started.is_set():
            refresh_started.set()
            await release_refresh.wait()
            return None
        return await original_refresh(owner, task_id, current_grant_id, cancelling=cancelling)

    monkeypatch.setattr(type(runs), "wait_coordination_worker", fail_wait_once)
    monkeypatch.setattr(service, "_refresh_rotated_authority", stale_none_refresh)

    url = "/api/coordination/tasks"
    first = (await client.post(url, json={"request_id": "refresh-race", "objective": "wait"})).raise_for_status().json()
    task_id = first["task"]["id"]
    await asyncio.wait_for(entered.wait(), 10)
    await asyncio.wait_for(refresh_started.wait(), 10)
    try:
        assert (await client.put(f"{url}/{task_id}/authorization")).raise_for_status().json()["authorization_required"] is False
    finally:
        release_refresh.set()
        state.release_worker.set()

    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert finished["authorization_required"] is False


@pytest.mark.asyncio
async def test_managed_worker_retries_admission_409_after_grant_rotation(worker_gateway, monkeypatch):
    import asyncio

    from app.gateway import services as gateway_services

    client, _, state, entered, _ = worker_gateway
    url = "/api/coordination/tasks"
    first = (await client.post(url, json={"request_id": "admit-409-rotate", "objective": "wait"})).raise_for_status().json()
    task_id = first["task"]["id"]
    await asyncio.wait_for(entered.wait(), 10)

    original_start_run = gateway_services.start_run
    rotated_before_sql_admit = False

    async def rotate_before_second_start_run(body, thread_id, request, **kwargs):
        nonlocal rotated_before_sql_admit
        if not rotated_before_sql_admit:
            rotated_before_sql_admit = True
            assert (await client.put(f"{url}/{task_id}/authorization")).raise_for_status().json()["authorization_required"] is False
        return await original_start_run(body, thread_id, request, **kwargs)

    monkeypatch.setattr(gateway_services, "start_run", rotate_before_second_start_run)
    (await client.post(f"{url}/{task_id}/inputs", json={"request_id": "turn-2", "content": "continue"})).raise_for_status()
    state.release_worker.set()

    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert rotated_before_sql_admit is True
    assert finished["execution"]["turn"] == 2
    assert finished["authorization_required"] is False


@pytest.mark.asyncio
async def test_coordinator_restarts_planning_after_grant_rotation_during_model_call(worker_gateway, monkeypatch):
    import asyncio

    from langchain_core.messages import AIMessage

    client, _, state, _, _ = worker_gateway
    planning_started, release_planning = asyncio.Event(), asyncio.Event()
    calls = 0

    async def plan_with_rotation(_messages):
        nonlocal calls
        calls += 1
        if calls == 1:
            planning_started.set()
            await release_planning.wait()
        return AIMessage(content="", tool_calls=[{"name": "submit_task_decision", "id": f"decision-{calls}", "args": {"tasks": [{"key": "draft", "objective": "Write a draft"}]}}])

    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(side_effect=plan_with_rotation)
    monkeypatch.setattr("app.gateway.coordinator_agent.create_chat_model", lambda **_: model)
    monkeypatch.setattr("app.gateway.coordination_workers.RECOVERY_INTERVAL", 0.1)
    state.coordination_workers.start_recovery()

    url = "/api/coordination/tasks"
    root = (await client.post(url, json={"request_id": "planner-rotate", "coordinator": True, "objective": "Write a draft"})).raise_for_status().json()
    task_id = root["task"]["id"]
    await asyncio.wait_for(planning_started.wait(), 10)
    try:
        assert (await client.put(f"{url}/{task_id}/authorization")).raise_for_status().json()["authorization_required"] is False
    finally:
        release_planning.set()

    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert calls == 2
    assert [(child["objective"], child["status"]) for child in finished["children"]] == [("Write a draft", "succeeded")]


@pytest.mark.asyncio
async def test_managed_worker_rejected_resume_preserves_pending_interrupt_for_retry(worker_gateway):
    from langgraph.types import interrupt

    from deerflow.config.app_config import get_app_config

    client, _, state, _, _ = worker_gateway
    payload = {
        "version": 2,
        "kind": "hitl_approval",
        "request_id": "req-1",
        "transport": "checkpoint",
        "allowed_decisions": ["approve", "reject", "edit"],
        "pending_tool_call_ids": ["call-1"],
        "actions": [
            {
                "request_id": "req-1",
                "tool_call_id": "call-1",
                "tool_name": "write_file",
                "args": {"path": "/tmp/a"},
                "args_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            }
        ],
    }

    async def hitl_interrupt(prompt, _runtime):
        if prompt == "hitl-pause":
            interrupt(payload)

    state.present_worker_report = hitl_interrupt
    get_app_config().hitl_approval.enabled = True
    url = "/api/coordination/tasks"

    # 422 validation rejection must leave the pending interrupt intact for retry.
    first = (await client.post(url, json={"request_id": "hitl-422", "objective": "hitl-pause"})).raise_for_status().json()
    task_id = first["task"]["id"]
    paused = await _wait_for_worker(client, task_id, "execution", "status", "waiting_for_input")
    target = f"/api/threads/{first['assignment']['thread_id']}/runs"
    bad = await client.post(
        target,
        json={"command": {"resume": {"responses": [{"request_id": "stale", "tool_call_id": "call-1", "option_id": "approve"}]}}},
        headers={"Idempotency-Key": "bad-422"},
    )
    assert bad.status_code == 422
    view = (await client.get(f"{url}/{task_id}")).raise_for_status().json()
    assert view["task"]["status"] == "running"
    assert view["execution"]["id"] == paused["execution"]["id"]
    assert view["execution"]["status"] == "waiting_for_input"

    good = await client.post(
        target,
        json={"command": {"resume": {"responses": [{"request_id": "req-1", "tool_call_id": "call-1", "option_id": "approve"}]}}},
        headers={"Idempotency-Key": "good-after-422"},
    )
    assert good.status_code == 200, good.text
    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert finished["task"]["status"] == "succeeded"

    # 409 hitl_approval_disabled must not leave an orphaned admitting row blocking all-reject.
    second = (await client.post(url, json={"request_id": "hitl-409", "objective": "hitl-pause"})).raise_for_status().json()
    task_id_2 = second["task"]["id"]
    paused_2 = await _wait_for_worker(client, task_id_2, "execution", "status", "waiting_for_input")
    get_app_config().hitl_approval.enabled = False
    target_2 = f"/api/threads/{second['assignment']['thread_id']}/runs"
    disabled = await client.post(
        target_2,
        json={"command": {"resume": {"responses": [{"request_id": "req-1", "tool_call_id": "call-1", "option_id": "approve"}]}}},
        headers={"Idempotency-Key": "approve-while-disabled"},
    )
    assert disabled.status_code == 409
    assert "hitl_approval_disabled" in str(disabled.json()["detail"])
    view_2 = (await client.get(f"{url}/{task_id_2}")).raise_for_status().json()
    assert view_2["task"]["status"] == "running"
    assert view_2["execution"]["id"] == paused_2["execution"]["id"]
    assert view_2["execution"]["status"] == "waiting_for_input"

    escape = await client.post(
        target_2,
        json={"command": {"resume": {"responses": [{"request_id": "req-1", "tool_call_id": "call-1", "option_id": "reject"}]}}},
        headers={"Idempotency-Key": "reject-after-409"},
    )
    assert escape.status_code == 200, escape.text
    finished_2 = await _wait_for_worker(client, task_id_2, "task", "status", "succeeded")
    assert finished_2["task"]["status"] == "succeeded"


@pytest.mark.asyncio
async def test_managed_worker_resume_409_in_recovery_preserves_rotated_grant_and_aborts_stale_conflict(worker_gateway, monkeypatch):
    from langgraph.types import interrupt

    from app.gateway import services as gateway_services
    from deerflow.config.app_config import get_app_config

    client, _, state, _, owner = worker_gateway
    payload = {
        "version": 2,
        "kind": "hitl_approval",
        "request_id": "req-1",
        "transport": "checkpoint",
        "allowed_decisions": ["approve", "reject"],
        "pending_tool_call_ids": ["call-1"],
        "actions": [{"request_id": "req-1", "tool_call_id": "call-1", "tool_name": "write_file", "args": {"path": "/tmp/a"}}],
    }

    async def hitl_interrupt(prompt, _runtime):
        if prompt == "hitl-pause":
            interrupt(payload)

    state.present_worker_report = hitl_interrupt
    url = "/api/coordination/tasks"
    workers = state.coordination_workers

    # Bound/non-admitting executions must never be deleted by abort_unadmitted_resume.
    first = (await client.post(url, json={"request_id": "hitl-rec-rotate", "objective": "hitl-pause"})).raise_for_status().json()
    task_id = first["task"]["id"]
    paused = await _wait_for_worker(client, task_id, "execution", "status", "waiting_for_input")
    assert await workers.repo.abort_unadmitted_resume(owner, task_id, paused["execution"]["id"]) is False

    # 409 caused by a grant rotation during recovery admission must preserve the admitting resume row.
    get_app_config().hitl_approval.enabled = True
    _, admitting_exec, _ = await workers.repo.resume(owner, task_id, key="rec-rotate", value={"responses": [{"request_id": "req-1", "tool_call_id": "call-1", "option_id": "approve"}]})
    assert await workers.repo.abort_unadmitted_resume(owner, task_id, paused["execution"]["id"]) is False
    original_start_run = gateway_services.start_run
    rotated_once = False

    async def rotate_on_resume_admit(body, thread_id, request, **kwargs):
        nonlocal rotated_once
        if not rotated_once:
            rotated_once = True
            assert (await client.put(f"{url}/{task_id}/authorization")).raise_for_status().json()["authorization_required"] is False
        return await original_start_run(body, thread_id, request, **kwargs)

    monkeypatch.setattr(gateway_services, "start_run", rotate_on_resume_admit)
    await workers.repo.view(owner, task_id)
    await workers.recover_once()
    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert rotated_once is True
    assert finished["execution"]["id"] == admitting_exec["id"]
    assert finished["task"]["status"] == "succeeded"

    # Non-rotation 409 (hitl_approval_disabled) during recovery must abort the admitting resume row instead of looping.
    monkeypatch.setattr(gateway_services, "start_run", original_start_run)
    second = (await client.post(url, json={"request_id": "hitl-rec-disabled", "objective": "hitl-pause"})).raise_for_status().json()
    task_id_2 = second["task"]["id"]
    paused_2 = await _wait_for_worker(client, task_id_2, "execution", "status", "waiting_for_input")
    get_app_config().hitl_approval.enabled = False
    await workers.repo.resume(owner, task_id_2, key="rec-disabled", value={"responses": [{"request_id": "req-1", "tool_call_id": "call-1", "option_id": "approve"}]})

    await workers.recover_once()
    driver = workers._drivers.get((owner, task_id_2))
    assert driver is not None
    with pytest.raises(AgentRunError) as exc_info:
        await driver
    assert exc_info.value.status_code == 409

    view_2 = (await client.get(f"{url}/{task_id_2}")).raise_for_status().json()
    assert view_2["task"]["status"] == "running"
    assert view_2["execution"]["id"] == paused_2["execution"]["id"]
    assert view_2["execution"]["status"] == "waiting_for_input"

    # Subsequent recovery pass sees waiting_for_input and completes cleanly without retrying _admit.
    admit_calls = 0

    async def fail_if_admitted(*_args, **_kwargs):
        nonlocal admit_calls
        admit_calls += 1
        raise AssertionError("_admit should not run for waiting_for_input")

    monkeypatch.setattr(gateway_services, "start_run", fail_if_admitted)
    await workers.recover_once()
    if (driver_2 := workers._drivers.get((owner, task_id_2))) is not None:
        await driver_2
    assert admit_calls == 0


@pytest.mark.asyncio
async def test_managed_worker_direct_resume_rotation_409_aborts_row_for_client_retry(worker_gateway, monkeypatch):
    from langgraph.types import interrupt

    from app.gateway import services as gateway_services
    from deerflow.config.app_config import get_app_config
    from deerflow.persistence.coordination.workers import is_interrupt_resume

    assert is_interrupt_resume({"resume_key": "k", "frozen_input": {"command": {"resume": {}}}}) is True
    assert is_interrupt_resume({"resume_key": "k", "frozen_input": {"messages": []}}) is False

    client, _, state, _, owner = worker_gateway
    payload = {
        "version": 2,
        "kind": "hitl_approval",
        "request_id": "req-1",
        "transport": "checkpoint",
        "allowed_decisions": ["approve", "reject"],
        "pending_tool_call_ids": ["call-1"],
        "actions": [{"request_id": "req-1", "tool_call_id": "call-1", "tool_name": "write_file", "args": {"path": "/tmp/a"}}],
    }

    async def hitl_interrupt(prompt, _runtime):
        if prompt == "hitl-pause":
            interrupt(payload)

    state.present_worker_report = hitl_interrupt
    get_app_config().hitl_approval.enabled = True
    url = "/api/coordination/tasks"
    workers = state.coordination_workers

    first = (await client.post(url, json={"request_id": "hitl-direct-rotate", "objective": "hitl-pause"})).raise_for_status().json()
    task_id = first["task"]["id"]
    paused = await _wait_for_worker(client, task_id, "execution", "status", "waiting_for_input")

    original_start_run = gateway_services.start_run
    rotated_once = False

    async def rotate_before_direct_resume(body, thread_id, request, **kwargs):
        nonlocal rotated_once
        if not rotated_once and body.command is not None:
            rotated_once = True
            assert (await client.put(f"{url}/{task_id}/authorization")).raise_for_status().json()["authorization_required"] is False
        return await original_start_run(body, thread_id, request, **kwargs)

    monkeypatch.setattr(gateway_services, "start_run", rotate_before_direct_resume)
    target = f"/api/threads/{first['assignment']['thread_id']}/runs"
    resume_body = {"command": {"resume": {"responses": [{"request_id": "req-1", "tool_call_id": "call-1", "option_id": "approve"}]}}}

    conflict = await client.post(target, json=resume_body, headers={"Idempotency-Key": "direct-rotate-key"})
    assert conflict.status_code == 409
    assert rotated_once is True

    view = (await client.get(f"{url}/{task_id}")).raise_for_status().json()
    assert view["task"]["status"] == "running"
    assert view["execution"]["id"] == paused["execution"]["id"]
    assert view["execution"]["status"] == "waiting_for_input"

    # Recovery must not admit a request whose direct HTTP response returned 409.
    await workers.recover_once()
    if (driver := workers._drivers.get((owner, task_id))) is not None:
        await driver
    after_recovery = (await client.get(f"{url}/{task_id}")).raise_for_status().json()
    assert after_recovery["execution"]["id"] == paused["execution"]["id"]
    assert after_recovery["execution"]["status"] == "waiting_for_input"

    # Keyed client retry against the fresh grant must succeed.
    retry = await client.post(target, json=resume_body, headers={"Idempotency-Key": "direct-rotate-key"})
    assert retry.status_code == 200, retry.text
    finished = await _wait_for_worker(client, task_id, "task", "status", "succeeded")
    assert finished["task"]["status"] == "succeeded"
