"""Offline integration of lazy Agent skill views and AIO acquisition."""

from __future__ import annotations

import asyncio
import atexit
import base64
import json
import re
import shlex
import threading
from collections import UserDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from agent_sandbox import Sandbox as AioClient
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.tools import ToolRuntime
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.runtime import Runtime
from langgraph.types import Overwrite

from deerflow.agents.factory import create_deerflow_agent
from deerflow.agents.features import RuntimeFeatures
from deerflow.community.aio_sandbox import aio_sandbox_provider as aio_mod
from deerflow.community.aio_sandbox.backend import InstanceProbe
from deerflow.community.aio_sandbox.local_backend import LocalContainerBackend
from deerflow.community.aio_sandbox.remote_backend import _provisioner_extra_mounts_payload
from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.config.paths import Paths
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.skills_config import SkillsConfig
from deerflow.sandbox import lease as sandbox_lease
from deerflow.sandbox.exceptions import SandboxAuthorizationError, SandboxRuntimeError
from deerflow.sandbox.lease import SANDBOX_LEASE_OWNER_CONTEXT_KEY, get_sandbox_lease_manager, sandbox_lease_owner
from deerflow.sandbox.middleware import SandboxMiddleware
from deerflow.sandbox.recovery import SandboxFailureEvidence, SandboxInstanceRef
from deerflow.sandbox.sandbox_provider import reset_sandbox_provider, set_sandbox_provider
from deerflow.sandbox.skill_view import SHARED_THREAD_SKILL_VIEW_STATE_KEY
from deerflow.sandbox.tools import bash_tool, ensure_sandbox_initialized, ensure_sandbox_initialized_async
from deerflow.skills.storage import get_or_new_user_skill_storage


class _RecordingContainerBackend(LocalContainerBackend):
    """Replace container I/O, retaining the provider's real mount/identity code."""

    def __init__(self) -> None:
        self._network_mode = "open"
        self.crashed: set[str] = set()
        self._runtime = "recording"
        self.created: list[tuple[str | None, str, dict]] = []
        self.discovered: list[str] = []
        self.running: dict[str, SandboxInfo] = {}

    def discover(self, sandbox_id: str) -> SandboxInfo | None:
        self.discovered.append(sandbox_id)
        return self.running.get(sandbox_id)

    def create(self, thread_id: str | None, sandbox_id: str, **kwargs) -> SandboxInfo:
        self.created.append((thread_id, sandbox_id, kwargs))
        info = SandboxInfo(sandbox_id=sandbox_id, sandbox_url="http://sandbox.invalid", container_id=f"generation-{len(self.created)}")
        self.running[sandbox_id] = info
        return info

    def is_alive(self, info: SandboxInfo) -> bool:
        return info.sandbox_id in self.running and info.sandbox_id not in self.crashed

    def destroy(self, info: SandboxInfo) -> None:
        self.running.pop(info.sandbox_id, None)
        self.crashed.discard(info.sandbox_id)

    def inspect_runtime(self, sandbox_id: str) -> SandboxInfo | None:
        return self.running.get(sandbox_id)

    def probe_instance(self, info: SandboxInfo) -> InstanceProbe:
        current = self.inspect_runtime(info.sandbox_id)
        if current is None:
            return "gone"
        if current.generation != info.generation:
            return "replaced"
        return "stopped" if info.sandbox_id in self.crashed else "ready"

    def is_absent(self, sandbox_id: str) -> bool:
        return sandbox_id not in self.running

    def complete_absent_teardown(self, sandbox_id: str) -> None:
        assert self.is_absent(sandbox_id)


def _mock_aio_transport(monkeypatch, transport):
    def client(**kwargs):
        return AioClient(**{**kwargs, "httpx_client": httpx.Client(transport=httpx.MockTransport(transport))})

    monkeypatch.setattr("deerflow.community.aio_sandbox.aio_sandbox.AioSandboxClient", client)


def _record_remote_files(monkeypatch):
    files = {}
    downloads = []

    def remote_files(request):
        if request.url.path == "/v1/file/download":
            downloads.append(request.url.params["path"])
            data = files.get(downloads[-1])
            return httpx.Response(404) if data is None else httpx.Response(200, content=data)
        body = json.loads(request.content)
        if request.url.path == "/v1/file/write":
            files[body["file"]] = base64.b64decode(body["content"]) if body.get("encoding") == "base64" else body["content"].encode("utf-8")
            result = {"file": body["file"], "bytes_written": len(files[body["file"]])}
        elif request.url.path == "/v1/shell/exec":
            command = body["command"]
            output = ""
            if command.startswith("test -f "):
                path = command.split()[2]
                output = "OK" if path in files and f"-eq {len(files[path])} " in command else "MISSING"
            result = {"session_id": "default", "command": command, "status": "completed", "exit_code": 0, "output": output}
        else:
            raise AssertionError(request.url)
        return httpx.Response(200, json={"success": True, "message": "ok", "data": result})

    _mock_aio_transport(monkeypatch, remote_files)
    return downloads


def _write_skill(root: Path, name: str) -> None:
    target = root / name / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"---\nname: {name}\ndescription: Test skill\n---\n\n# {name}\n", encoding="utf-8")


@pytest.fixture
def lazy_aio_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = Paths(base_dir=tmp_path / "state")
    skills_root = tmp_path / "skills"
    config = SimpleNamespace(
        sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", idle_timeout=0),
        skills=SkillsConfig(path=str(skills_root)),
        stream_bridge=None,
    )
    extensions = ExtensionsConfig()
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: paths)
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.config.extensions_config.ExtensionsConfig.from_file", lambda *a, **kw: extensions)
    monkeypatch.setattr("deerflow.config.extensions_config.get_extensions_config", lambda: extensions)

    for name in ("public-allowed", "public-denied"):
        _write_skill(skills_root / "public", name)
    for name in ("custom-allowed", "custom-denied"):
        _write_skill(paths.user_custom_skills_dir("alice"), name)
    for name in ("integration-allowed", "integration-denied"):
        _write_skill(paths.integration_skills_dir() / "test-provider", name)
    _write_skill(skills_root / "custom", "legacy-denied")

    backend = _RecordingContainerBackend()
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_create_backend", lambda self: backend)
    # No daemon, signal handler, or startup orphan probe is needed for the
    # deterministic single-provider lifecycle under test.
    for method in ("_register_signal_handlers", "_reconcile_orphans", "_start_lease_renewal"):
        monkeypatch.setattr(aio_mod.AioSandboxProvider, method, lambda self: None)
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda *a, **kw: True)

    async def ready(*args, **kwargs):
        return True

    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready_async", ready)
    provider = aio_mod.AioSandboxProvider()
    set_sandbox_provider(provider)
    try:
        yield SimpleNamespace(paths=paths, provider=provider, backend=backend)
    finally:
        try:
            provider.shutdown()
        finally:
            atexit.unregister(provider.shutdown)
            reset_sandbox_provider()


def _tool_runtime(state: dict, context: dict | None) -> ToolRuntime:
    return ToolRuntime(
        state=state,
        context=context,
        config={"configurable": {}},
        stream_writer=lambda _: None,
        tools=[],
        tool_call_id="first-sandbox-tool",
        store=None,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("async_init", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("user_id", ["alice", "carol"])
@pytest.mark.parametrize("sdk", [False, True], ids=["explicit-config", "sdk"])
async def test_unrestricted_aio_thread_projects_skills_for_userdata_pvc(lazy_aio_env, monkeypatch, provisioner_module, async_init, user_id, sdk):
    env = lazy_aio_env
    config = aio_mod.get_app_config()
    config.sandbox = SandboxConfig(
        use="deerflow.community.aio_sandbox:AioSandboxProvider",
        provisioner_url="http://provisioner.invalid",
        thread_skill_views=True,
    )
    monkeypatch.setenv("DEER_FLOW_HOST_BASE_DIR", "/state")
    provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
    provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
    provisioner_module.SKILLS_PVC_NAME = "skills-pvc"
    _write_skill(env.paths.user_custom_skills_dir("bob"), "bob-private")
    get_or_new_user_skill_storage("alice", app_config=config).set_skill_enabled_state("custom-denied", False)

    thread_id = "pvc-thread"
    state = {"messages": [HumanMessage(content="Hello")]}
    context = {"thread_id": thread_id, "user_id": user_id}
    if sdk:
        compile_graph = Mock()
        monkeypatch.setattr("deerflow.agents.factory.create_agent", compile_graph)
        model = FakeMessagesListChatModel(responses=[AIMessage(content="Hello")])
        create_deerflow_agent(model, features=RuntimeFeatures(sandbox=True))
        middleware = next(middleware for middleware in compile_graph.call_args.kwargs["middleware"] if isinstance(middleware, SandboxMiddleware))
    else:
        middleware = SandboxMiddleware(lazy_init=True, app_config=config)
    runtime = Runtime(context=context)
    if async_init:
        assert await middleware.abefore_agent(state, runtime) is None
    else:
        assert middleware.before_agent(state, runtime) is None
    assert env.backend.created == []

    view = env.paths.thread_skills_view_dir(thread_id, user_id=user_id)
    for path in ("public/public-allowed", "integrations/test-provider/integration-allowed"):
        assert (view / path / "SKILL.md").is_file()
    assert (view / "custom/custom-allowed/SKILL.md").is_file() == (user_id == "alice")
    assert (view / "legacy/legacy-denied/SKILL.md").is_file() == (user_id == "carol")
    assert not (view / "custom/bob-private").exists()
    assert not (view / "custom/custom-denied").exists()

    tool_runtime = _tool_runtime(state, context)
    if async_init:
        sandbox = await ensure_sandbox_initialized_async(tool_runtime)
    else:
        sandbox = ensure_sandbox_initialized(tool_runtime)

    [(created_thread, _, options)] = env.backend.created
    assert created_thread == thread_id
    payload = _provisioner_extra_mounts_payload(options["extra_mounts"])
    pod = provisioner_module._build_pod(
        sandbox.id,
        thread_id,
        user_id=user_id,
        extra_mounts=[provisioner_module.ExtraMount(**mount) for mount in payload],
    )
    mounts = {mount.mount_path: mount for mount in pod.spec.containers[0].volume_mounts}
    assert "/mnt/skills" not in mounts
    assert all(volume.name != "skills" for volume in pod.spec.volumes)
    for category in ("public", "custom", "legacy", "integrations"):
        mount = mounts[f"/mnt/skills/{category}"]
        assert mount.name == "user-data"
        assert mount.sub_path == f"deer-flow/users/{user_id}/threads/{thread_id}/skills_view/{category}"
        assert mount.read_only is True


def test_unrestricted_aio_thread_refreshes_existing_view_after_flag_disabled(lazy_aio_env):
    env = lazy_aio_env
    config = aio_mod.get_app_config()
    config.sandbox.thread_skill_views = True
    thread_id = "pvc-existing-view"
    user_id = "alice"
    state = {"messages": [HumanMessage(content="Hello")]}
    middleware = SandboxMiddleware(lazy_init=True, app_config=config)

    middleware.before_agent(state, Runtime(context={"thread_id": thread_id, "user_id": user_id}))
    view = env.paths.thread_skills_view_dir(thread_id, user_id=user_id)
    assert (view / "custom/custom-allowed/SKILL.md").is_file()

    config.sandbox.thread_skill_views = False
    _write_skill(env.paths.user_custom_skills_dir(user_id), "custom-added")
    context = {"thread_id": thread_id, "user_id": user_id}
    middleware.before_agent(state, Runtime(context=context))
    assert (view / "custom/custom-added/SKILL.md").is_file()

    ensure_sandbox_initialized(_tool_runtime(state, context))
    [(created_thread, _, options)] = env.backend.created
    assert created_thread == thread_id
    skill_mounts = {destination: (Path(source), read_only) for source, destination, read_only in options["extra_mounts"] if destination.startswith("/mnt/skills/")}
    assert skill_mounts == {f"/mnt/skills/{category}": (view / category, True) for category in ("public", "custom", "legacy", "integrations")}


@pytest.mark.anyio
@pytest.mark.parametrize("async_init", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("context_type", [dict, UserDict, MappingProxyType], ids=["dict", "mutable-mapping", "read-only"])
async def test_unrestricted_pvc_sandbox_denial_discards_stale_binding(lazy_aio_env, monkeypatch, async_init, context_type):
    config = aio_mod.get_app_config()
    config.sandbox.thread_skill_views = True
    calls = []

    def deny(**_kwargs):
        calls.append("denied")
        raise SandboxAuthorizationError("sandbox access denied")

    async def deny_async(**kwargs):
        deny(**kwargs)

    monkeypatch.setattr("deerflow.sandbox.middleware.authorize_sandbox_execution", deny)
    monkeypatch.setattr("deerflow.sandbox.middleware.authorize_sandbox_execution_async", deny_async)
    monkeypatch.setattr("deerflow.sandbox.tools.authorize_sandbox_execution", deny)
    monkeypatch.setattr("deerflow.sandbox.tools.authorize_sandbox_execution_async", deny_async)
    context = context_type({"thread_id": "pvc-denied", "user_id": "alice", "sandbox_id": "old-sandbox"})
    state = {"messages": [HumanMessage(content="Hello")], "sandbox": {"sandbox_id": "old-sandbox"}}
    middleware = SandboxMiddleware(lazy_init=True, app_config=config)
    runtime = Runtime(context=context)
    read_only = context_type is MappingProxyType
    expected = pytest.raises(SandboxRuntimeError, match="Clearing a stale sandbox binding requires a mutable run context") if read_only else nullcontext()
    with expected:
        update = await middleware.abefore_agent(state, runtime) if async_init else middleware.before_agent(state, runtime)

    assert calls == ["denied"]
    if read_only:
        assert context["sandbox_id"] == "old-sandbox"
        assert lazy_aio_env.backend.created == []
        assert lazy_aio_env.backend.discovered == []
        return

    assert update == {"sandbox": Overwrite(None)}
    assert "sandbox_id" not in context

    tool_runtime = _tool_runtime({**state, **update}, context)
    with pytest.raises(SandboxAuthorizationError, match="sandbox access denied"):
        if async_init:
            await ensure_sandbox_initialized_async(tool_runtime)
        else:
            ensure_sandbox_initialized(tool_runtime)
    assert calls == ["denied", "denied"]
    assert lazy_aio_env.backend.created == []
    assert lazy_aio_env.backend.discovered == []


@pytest.mark.anyio
@pytest.mark.parametrize("async_init", [False, True], ids=["sync", "async"])
async def test_lazy_aio_projects_before_first_tool_and_reuses_filtered_mounts(lazy_aio_env, async_init):
    env = lazy_aio_env
    thread_id = "thread-policy"
    shared_id = env.provider._sandbox_id_for_thread(thread_id, "alice")
    allowed = {"public-allowed", "custom-allowed", "integration-allowed"}
    middleware = SandboxMiddleware(lazy_init=True, available_skills=allowed)
    context = {"thread_id": thread_id, "user_id": "alice"}
    state = {"messages": [HumanMessage(content="Hello, how are you?")]}
    runtime = Runtime(context=context)

    if async_init:
        update = await middleware.abefore_agent(state, runtime)
    else:
        update = middleware.before_agent(state, runtime)

    projection = env.paths.thread_skills_view_dir(thread_id, user_id="alice")
    # No sandbox yet, but the viewed skills are checkpointed for resumed runs.
    assert update[SHARED_THREAD_SKILL_VIEW_STATE_KEY] == tuple(sorted(allowed))
    assert "sandbox" not in state
    assert "sandbox_id" not in context
    assert env.backend.created == []
    assert env.backend.discovered == []
    assert (projection / "public/public-allowed/SKILL.md").is_file()
    assert (projection / "custom/custom-allowed/SKILL.md").is_file()
    assert (projection / "integrations/test-provider/integration-allowed/SKILL.md").is_file()
    assert not any(projection.rglob("*-denied"))

    tool_runtime = _tool_runtime(state, context)
    if async_init:
        sandbox = await ensure_sandbox_initialized_async(tool_runtime)
    else:
        sandbox = ensure_sandbox_initialized(tool_runtime)

    policy_id = env.provider._sandbox_id_for_thread(thread_id, "alice")
    assert sandbox.id == policy_id != shared_id
    assert env.backend.discovered == [policy_id]
    assert len(env.backend.created) == 1
    created_thread, created_id, kwargs = env.backend.created[0]
    assert (created_thread, created_id) == (thread_id, policy_id)
    skill_mounts = {destination: (Path(source), read_only) for source, destination, read_only in kwargs["extra_mounts"] if destination.startswith("/mnt/skills/")}
    assert skill_mounts == {f"/mnt/skills/{category}": (projection / category, True) for category in ("public", "custom", "legacy", "integrations")}
    assert kwargs["config_mount_exclusion_root"] == "/mnt/skills"
    assert state["sandbox"] == {"sandbox_id": policy_id}
    assert context["sandbox_id"] == policy_id

    # A later run can narrow the stable mounted view before claiming this
    # thread's warm sandbox. It must not fall back to shared-view discovery.
    if async_init:
        await middleware.aafter_agent(state, runtime)
    else:
        middleware.after_agent(state, runtime)
    assert policy_id in env.provider._warm_pool
    narrowed = SandboxMiddleware(lazy_init=True, available_skills={"public-allowed"})
    next_context = {"thread_id": thread_id, "user_id": "alice"}
    next_state = {"messages": [HumanMessage(content="Hello again")]}
    next_runtime = Runtime(context=next_context)
    narrowed_update = await narrowed.abefore_agent(next_state, next_runtime) if async_init else narrowed.before_agent(next_state, next_runtime)
    assert narrowed_update[SHARED_THREAD_SKILL_VIEW_STATE_KEY] == ("public-allowed",)
    if async_init:
        reused = await ensure_sandbox_initialized_async(_tool_runtime(next_state, next_context))
    else:
        reused = ensure_sandbox_initialized(_tool_runtime(next_state, next_context))
    assert reused.id == policy_id
    assert len(env.backend.created) == 1
    assert env.backend.discovered == [policy_id]
    assert (skill_mounts["/mnt/skills/public"][0] / "public-allowed/SKILL.md").is_file()
    assert not (skill_mounts["/mnt/skills/custom"][0] / "custom-allowed").exists()
    assert not (skill_mounts["/mnt/skills/integrations"][0] / "test-provider/integration-allowed").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("async_init", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("reuse", ["scoped-cache", "lease-binding", "restored-owner", "isolated-skill-view"])
async def test_aio_replaces_crashed_sandbox_between_tool_calls(lazy_aio_env, monkeypatch, async_init, reuse):
    env = lazy_aio_env
    thread_id = "thread-crashed"
    context = None if reuse == "scoped-cache" else {"thread_id": thread_id, "user_id": "alice", SANDBOX_LEASE_OWNER_CONTEXT_KEY: "test-owner"}
    state = {}
    if reuse == "isolated-skill-view":
        middleware = SandboxMiddleware(lazy_init=True, available_skills={"public-allowed"}, isolate_skill_files=True)
        if async_init:
            await middleware.abefore_agent(state, Runtime(context=context))
        else:
            middleware.before_agent(state, Runtime(context=context))
    runtime = _tool_runtime(state, context)
    runtime.config["configurable"]["thread_id"] = thread_id
    first = await ensure_sandbox_initialized_async(runtime) if async_init else ensure_sandbox_initialized(runtime)

    if reuse == "restored-owner":
        runtime = _tool_runtime(runtime.state, {**context, SANDBOX_LEASE_OWNER_CONTEXT_KEY: "restored-owner"})
    env.backend.crashed.add(first.id)
    loop_thread = threading.get_ident()
    check_alive = env.backend.is_alive

    def check_off_loop(info: SandboxInfo) -> bool:
        if async_init:
            assert threading.get_ident() != loop_thread
        return check_alive(info)

    monkeypatch.setattr(env.backend, "is_alive", check_off_loop)
    replacement = await ensure_sandbox_initialized_async(runtime) if async_init else ensure_sandbox_initialized(runtime)

    assert replacement is not first
    assert replacement.id == first.id
    assert len(env.backend.created) == 2
    manager = get_sandbox_lease_manager(env.provider)
    if reuse == "restored-owner":
        manager.release("restored-owner")
    if context is not None:
        if reuse == "isolated-skill-view":
            if async_init:
                await middleware.aafter_agent(state, Runtime(context=context))
            else:
                middleware.after_agent(state, Runtime(context=context))
        else:
            manager.release("test-owner")


@pytest.mark.anyio
async def test_cached_probe_uses_owned_worker_when_default_executor_is_busy(lazy_aio_env):
    env = lazy_aio_env
    context = {"thread_id": "busy-executor", "user_id": "alice", SANDBOX_LEASE_OWNER_CONTEXT_KEY: "test-owner"}
    runtime = _tool_runtime({}, context)
    first = await ensure_sandbox_initialized_async(runtime)
    manager = get_sandbox_lease_manager(env.provider)
    loop = asyncio.get_running_loop()
    worker_started = asyncio.Event()
    release_worker = threading.Event()
    previous_executor = loop._default_executor
    with ThreadPoolExecutor(max_workers=1) as pool:
        loop.set_default_executor(pool)

        def busy_worker():
            loop.call_soon_threadsafe(worker_started.set)
            release_worker.wait()

        busy = asyncio.create_task(asyncio.to_thread(busy_worker))
        reuse = None
        try:
            await asyncio.wait_for(worker_started.wait(), 5)
            reuse = asyncio.create_task(manager.reuse_or_acquire_ref_async("test-owner", first.id, thread_id="busy-executor", user_id="alice"))
            assert (await asyncio.wait_for(asyncio.shield(reuse), 5)).sandbox is first
        finally:
            release_worker.set()
            await busy
            if reuse is not None:
                await reuse
            loop._default_executor = previous_executor
            await manager.release_async("test-owner")


@pytest.mark.anyio
async def test_aio_acquire_waits_for_concurrent_cached_crash_teardown(lazy_aio_env, monkeypatch):
    env = lazy_aio_env
    thread_id = "thread-teardown"
    runtime = _tool_runtime({}, {"thread_id": thread_id, "user_id": "alice"})
    first = await ensure_sandbox_initialized_async(runtime)
    env.backend.crashed.add(first.id)
    destroying = asyncio.Event()
    waiting = asyncio.Event()
    allow_destroy = threading.Event()
    loop = asyncio.get_running_loop()
    destroy = env.backend.destroy
    hold_async = env.provider._acquire_serializer.hold_async

    def blocked_destroy(info: SandboxInfo) -> None:
        loop.call_soon_threadsafe(destroying.set)
        assert allow_destroy.wait(timeout=5)
        destroy(info)

    @asynccontextmanager
    async def mark_waiting(key):
        waiting.set()
        async with hold_async(key):
            yield

    with monkeypatch.context() as race:
        race.setattr(env.backend, "destroy", blocked_destroy)
        replacement = asyncio.create_task(ensure_sandbox_initialized_async(runtime))
        contender = None
        try:
            await asyncio.wait_for(destroying.wait(), timeout=10)
            race.setattr(env.provider._acquire_serializer, "hold_async", mark_waiting)
            contender = asyncio.create_task(env.provider.acquire_async(thread_id, user_id="alice"))
            await asyncio.wait_for(waiting.wait(), timeout=10)
            assert len(env.backend.discovered) == 1
            assert not contender.done()
        finally:
            allow_destroy.set()
            await asyncio.gather(*(task for task in (replacement, contender) if task is not None), return_exceptions=True)

    assert replacement.result() is not first
    assert contender.result() == replacement.result().id == first.id
    assert len(env.backend.created) == 2


@pytest.mark.anyio
async def test_lost_aio_instance_recreates_only_the_authorized_skill_view(lazy_aio_env, monkeypatch):
    env = lazy_aio_env
    monkeypatch.setattr(env.backend, "probe_instance", lambda info: "gone" if env.backend.is_absent(info.sandbox_id) else "ready")
    middleware = SandboxMiddleware(lazy_init=True, available_skills={"public-allowed"})
    state = {"messages": [HumanMessage(content="Read the projected skill")]}
    context = {"thread_id": "thread-policy", "user_id": "alice"}
    runtime = Runtime(context=context)
    await middleware.abefore_agent(state, runtime)
    tool_runtime = _tool_runtime(state, context)
    try:
        first = await ensure_sandbox_initialized_async(tool_runtime)
        env.backend.running.pop(first.id)
        env.provider.report_failure(SandboxInstanceRef(first.id, first), SandboxFailureEvidence.SUSPECT)
        current = await ensure_sandbox_initialized_async(tool_runtime)
        assert current is not first and current.id == first.id
        assert [sid for _, sid, _ in env.backend.created] == [first.id, first.id]
        original, replacement = [options for _, _, options in env.backend.created]
        assert replacement["extra_mounts"] == original["extra_mounts"]
        assert replacement["config_mount_exclusion_root"] == "/mnt/skills"
        projection = env.paths.thread_skills_view_dir("thread-policy", user_id="alice")
        assert (projection / "public/public-allowed/SKILL.md").is_file()
        assert not any(projection.rglob("*-denied"))
        assert state["sandbox"] == {"sandbox_id": current.id}
    finally:
        await middleware.aafter_agent(state, runtime)


def _agent_calling_tool(tool, *, num_calls=1, lazy_init=True, downstream_middleware=(), runtime_middlewares=None, following_tools=(), **tool_args):
    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    sequence = [(tool, tool_args)] * num_calls + [(following, {}) for following in following_tools]
    calls = [AIMessage(content="", tool_calls=[{"name": current.name, "args": args, "id": f"call-{i}"}]) for i, (current, args) in enumerate(sequence)]
    model = Model(responses=[*calls, AIMessage(content="done"), AIMessage(content="no tool needed")])
    if runtime_middlewares is None:
        runtime_middlewares = [SandboxMiddleware(lazy_init=lazy_init), *downstream_middleware]
    return create_agent(model, tools=[tool, *following_tools], middleware=runtime_middlewares)


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("tool_fails", [False, True], ids=["success", "tool-error"])
async def test_graph_without_context_releases_only_its_acquired_aio_client(lazy_aio_env, monkeypatch, use_async, tool_fails):
    provider = lazy_aio_env.provider
    acquired = []
    release = Mock(wraps=provider.release_instance)
    monkeypatch.setattr(provider, "release_instance", release)

    def use(sandbox):
        acquired.append(sandbox)
        if tool_fails:
            raise RuntimeError("error after acquiring sandbox")
        return sandbox.id

    def sandbox_id(runtime: ToolRuntime) -> str:
        return use(ensure_sandbox_initialized(runtime))

    async def sandbox_id_async(runtime: ToolRuntime) -> str:
        return use(await ensure_sandbox_initialized_async(runtime))

    tool = StructuredTool.from_function(sandbox_id, coroutine=sandbox_id_async, description="Get the sandbox ID.")
    graph = _agent_calling_tool(tool)
    thread_id = "ownerless-thread"
    config = {"configurable": {"thread_id": thread_id}}

    async def invoke(state):
        if use_async:
            return await graph.ainvoke(state, config=config)
        return graph.invoke(state, config=config)

    state = {"messages": [HumanMessage(content="Get the sandbox ID.")]}
    if tool_fails:
        with pytest.raises(RuntimeError, match="error after acquiring sandbox"):
            await invoke(state)
    else:
        result = await invoke(state)
        assert any(isinstance(message, ToolMessage) and message.content == acquired[0].id for message in result["messages"])
        assert result["sandbox"] == {"sandbox_id": acquired[0].id}

    (original,) = acquired
    release.assert_called_once_with(SandboxInstanceRef(original.id, original))
    assert original.id in provider._warm_pool

    if not tool_fails:
        # A later run can see this checkpoint while a new client is active
        # under the same ID. Completing without a tool must leave it active.
        current = provider.acquire_instance(thread_id)
        assert current.sandbox_id == original.id and current.sandbox is not original
        await invoke({"messages": [HumanMessage(content="Say hello.")], "sandbox": result["sandbox"]})
        assert provider.get(original.id) is current.sandbox
        release.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("lazy_init", [True, False], ids=["lazy", "eager"])
async def test_read_only_context_supports_tool_scoped_acquisition(lazy_aio_env, use_async, lazy_init):
    def sandbox_id(runtime: ToolRuntime[MappingProxyType]) -> str:
        return ensure_sandbox_initialized(runtime).id

    async def sandbox_id_async(runtime: ToolRuntime[MappingProxyType]) -> str:
        return (await ensure_sandbox_initialized_async(runtime)).id

    tool = StructuredTool.from_function(sandbox_id, coroutine=sandbox_id_async, description="Get the sandbox ID.")
    graph = _agent_calling_tool(tool, lazy_init=lazy_init)
    context = MappingProxyType({"thread_id": "read-only-thread"})
    state = {"messages": [HumanMessage(content="Get the sandbox ID.")]}

    async def invoke():
        if use_async:
            return await graph.ainvoke(state, context=context)
        return graph.invoke(state, context=context)

    if lazy_init:
        result = await invoke()
        acquired_id = result["sandbox"]["sandbox_id"]
        assert any(isinstance(message, ToolMessage) and message.content == acquired_id for message in result["messages"])
        assert acquired_id in lazy_aio_env.provider._warm_pool
    else:
        with pytest.raises(SandboxRuntimeError, match="requires a mutable run context"):
            await invoke()
        assert lazy_aio_env.backend.discovered == []
        assert lazy_aio_env.backend.created == []


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("context", [None, MappingProxyType({"thread_id": "budget-thread"})], ids=["no-context", "read-only"])
@pytest.mark.parametrize("producer_kind", ["sandbox-tool", "subsequent-search", "next-run-search"])
async def test_ownerless_budgeted_output_is_readable_in_unmounted_aio(lazy_aio_env, monkeypatch, use_async, context, producer_kind):
    from deerflow.agents.middlewares import thread_data_middleware
    from deerflow.agents.middlewares.thread_data_middleware import ThreadDataMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_lead_runtime_middlewares
    from deerflow.agents.middlewares.tool_output_budget_middleware import ToolOutputBudgetMiddleware
    from deerflow.config.app_config import AppConfig
    from deerflow.sandbox.tools import read_file_tool

    env = lazy_aio_env
    monkeypatch.setitem(env.provider._config, "thread_data_mounts", False)
    monkeypatch.setattr(thread_data_middleware, "get_paths", lambda: env.paths)
    _record_remote_files(monkeypatch)
    app_config = AppConfig(sandbox=SandboxConfig(use="test"), tool_output={"externalize_min_chars": 100})
    # Use the production builder's order, including the host outputs path it advertises.
    middlewares = [m for m in build_lead_runtime_middlewares(app_config=app_config) if isinstance(m, (ToolOutputBudgetMiddleware, ThreadDataMiddleware, SandboxMiddleware))]
    payload = "结果\r\n" * 700

    def generate(runtime: ToolRuntime) -> str:
        ensure_sandbox_initialized(runtime)
        return payload if producer_kind == "sandbox-tool" else "ready"

    async def generate_async(runtime: ToolRuntime) -> str:
        await ensure_sandbox_initialized_async(runtime)
        return payload if producer_kind == "sandbox-tool" else "ready"

    async def invoke(tool, *, sandbox_state=None, **args):
        graph = _agent_calling_tool(tool, runtime_middlewares=middlewares, **args)
        state = {"messages": [HumanMessage(content="Use the sandbox.")]}
        if sandbox_state is not None:
            state["sandbox"] = sandbox_state
        config = {"configurable": {"thread_id": "budget-thread"}}
        return await graph.ainvoke(state, config=config, context=context) if use_async else graph.invoke(state, config=config, context=context)

    def search() -> str:
        return payload

    producer = StructuredTool.from_function(generate, coroutine=generate_async, description="Generate sandbox output.")
    search_tool = StructuredTool.from_function(search, description="Search for results.")
    generated = await invoke(producer, following_tools=[search_tool] if producer_kind == "subsequent-search" else [])
    if producer_kind == "next-run-search":
        # A new run can restore the ID even after the previous graph gave up
        # its holder. Its first tool has no client of its own.
        assert generated["sandbox"]["sandbox_id"] in env.provider._warm_pool
        generated = await invoke(search_tool, sandbox_state=generated["sandbox"])
    output_tool = producer if producer_kind == "sandbox-tool" else search_tool
    preview = next(m.content for m in generated["messages"] if isinstance(m, ToolMessage) and m.name == output_tool.name)
    path = re.search(r"saved to (/mnt/user-data/outputs/\S+)", preview).group(1)
    assert generated["sandbox"]["sandbox_id"] in env.provider._warm_pool
    read = await invoke(read_file_tool, path=path)
    assert next(m.content for m in read["messages"] if isinstance(m, ToolMessage)) == payload
    assert not (Path(generated["thread_data"]["outputs_path"]) / ".tool-results").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("with_context", [False, True], ids=["ownerless", "run-owned"])
async def test_remote_image_reaches_the_model_after_view_image(lazy_aio_env, monkeypatch, use_async, with_context):
    from deerflow.agents.middlewares.thread_data_middleware import ThreadDataMiddleware
    from deerflow.agents.middlewares.view_image_middleware import ViewImageMiddleware
    from deerflow.config.blob_storage_config import BlobStorageConfig
    from deerflow.tools.builtins.view_image_tool import view_image_tool

    env = lazy_aio_env
    monkeypatch.setitem(env.provider._config, "thread_data_mounts", False)
    monkeypatch.setattr("deerflow.storage.manager.get_blob_storage_config", lambda: BlobStorageConfig(enabled=False))
    downloads = _record_remote_files(monkeypatch)
    path = "/mnt/user-data/outputs/chart.png"
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    model_inputs = []

    def draw(runtime: ToolRuntime) -> str:
        ensure_sandbox_initialized(runtime).update_file(path, png)
        return path

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            model_inputs.append(messages)
            return super()._generate(messages, *args, **kwargs)

    model = Model(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "draw", "args": {}, "id": "draw-chart"}]),
            AIMessage(content="", tool_calls=[{"name": "view_image", "args": {"image_path": path}, "id": "view-chart"}]),
            AIMessage(content="done"),
        ]
    )
    graph = create_agent(
        model,
        tools=[StructuredTool.from_function(draw, description="Draw a chart."), view_image_tool],
        middleware=[ThreadDataMiddleware(base_dir=str(env.paths.base_dir)), SandboxMiddleware(lazy_init=True), ViewImageMiddleware()],
    )
    state = {"messages": [HumanMessage(content="Inspect the chart.")]}
    config = {"configurable": {"thread_id": "chart-thread"}}
    context = {"thread_id": "chart-thread"} if with_context else None
    result = await graph.ainvoke(state, config=config, context=context) if use_async else graph.invoke(state, config=config, context=context)

    viewed = next(m for m in result["messages"] if isinstance(m, ToolMessage) and m.tool_call_id == "view-chart")
    assert viewed.status == "success", viewed.content
    assert downloads == [path, path]
    metadata = result["viewed_images"][path]
    assert metadata["size"] == len(png) == 70 and "blob_ref" not in metadata
    assert not Path(metadata["actual_path"]).exists()
    blocks = model_inputs[-1][-1].content
    assert [b["image_url"]["url"] for b in blocks if b["type"] == "image_url"] == ["data:image/png;base64," + base64.b64encode(png).decode("ascii")]


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_ownerless_graph_keeps_container_between_tools_under_replica_pressure(lazy_aio_env, monkeypatch, use_async):
    env = lazy_aio_env
    monkeypatch.setitem(env.provider._config, "replicas", 1)
    containers = {}
    create = env.backend.create

    def create_container(thread_id, sandbox_id, **kwargs):
        info = create(thread_id, sandbox_id, **kwargs)
        host = f"container-{len(containers)}.invalid"
        info.sandbox_url = f"http://{host}"
        containers[host] = {}
        return info

    monkeypatch.setattr(env.backend, "create", create_container)
    commands = {}
    path = "/tmp/ownerless-proof"
    payload = "original container content"

    def remote(request):
        files = containers[request.url.host]
        body = json.loads(request.content)
        route = request.url.path
        if route == "/v1/file/write":
            files[body["file"]] = body["content"]
            data = {"file": body["file"], "bytes_written": len(body["content"])}
        elif route == "/v1/shell/exec":
            command = commands[request.url.host] = body["command"]
            assert command.endswith(f"cat {path}")
            data = {"session_id": "shell", "status": "running", "command": command}
        elif route == "/v1/shell/wait":
            data = {"status": "completed"}
        elif route == "/v1/shell/view":
            data = {
                "session_id": "shell",
                "status": "completed",
                "exit_code": 0 if path in files else 1,
                "output": files.get(path, "file missing"),
                "console": [{"ps1": "$ ", "command": commands[request.url.host], "output": files.get(path, "file missing")}],
            }
        else:
            raise AssertionError(route)
        return httpx.Response(200, json={"success": True, "data": data})

    _mock_aio_transport(monkeypatch, remote)
    model_waiting, resume = threading.Event(), threading.Event()

    def write_marker(runtime: ToolRuntime) -> str:
        ensure_sandbox_initialized(runtime).write_file(path, payload)
        return "written"

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            if messages[-1].type == "tool" and messages[-1].name == "write_marker":
                model_waiting.set()
                assert resume.wait(15)
            return super()._generate(messages, *args, **kwargs)

    model = Model(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "write_marker", "args": {}, "id": "write"}]),
            AIMessage(content="", tool_calls=[{"name": "bash", "args": {"command": f"cat {path}"}, "id": "read"}]),
            AIMessage(content="done"),
        ]
    )
    graph = create_agent(model, tools=[StructuredTool.from_function(write_marker, description="Write a marker."), bash_tool], middleware=[SandboxMiddleware(lazy_init=True)])
    state = {"messages": [HumanMessage(content="Read your file.")]}
    config = {"configurable": {"thread_id": "first"}}
    operation = graph.ainvoke(state, config=config) if use_async else asyncio.to_thread(graph.invoke, state, config=config)
    run = asyncio.create_task(operation)
    try:
        assert await asyncio.to_thread(model_waiting.wait, 10)
        (first_info,) = env.backend.running.values()
        await env.provider.acquire_instance_async("competing-thread")
        resume.set()
        result = await asyncio.wait_for(run, 10)
        assert next(m.content for m in result["messages"] if isinstance(m, ToolMessage) and m.tool_call_id == "read") == payload
        assert env.backend.running[first_info.sandbox_id] is first_info
        assert first_info.sandbox_id in env.provider._warm_pool
        await env.provider.acquire_instance_async("third-thread")
        assert first_info.sandbox_id not in env.backend.running
    finally:
        resume.set()
        await asyncio.gather(run, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("ending", ["model-error", "stream-close"])
async def test_ownerless_graph_releases_after_terminal_model_or_stream_exit(lazy_aio_env, use_async, ending):
    env = lazy_aio_env
    clients = []

    def sandbox_id(runtime: ToolRuntime) -> str:
        client = ensure_sandbox_initialized(runtime)
        clients.append(client)
        return client.id

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            if ending == "model-error" and isinstance(messages[-1], ToolMessage):
                assert env.provider.get(clients[0].id) is clients[0]
                raise RuntimeError("model failed after tool")
            return super()._generate(messages, *args, **kwargs)

    model = Model(responses=[AIMessage(content="", tool_calls=[{"name": "sandbox_id", "args": {}, "id": "acquire"}]), AIMessage(content="done")])
    graph = create_agent(model, tools=[StructuredTool.from_function(sandbox_id, description="Read the sandbox ID.")], middleware=[SandboxMiddleware()])
    state = {"messages": [HumanMessage(content="Use the sandbox.")]}
    config = {"configurable": {"thread_id": "terminal-graph"}}
    if ending == "model-error":
        with pytest.raises(RuntimeError, match="model failed after tool"):
            if use_async:
                await graph.ainvoke(state, config)
            else:
                graph.invoke(state, config)
    elif use_async:
        stream = graph.astream(state, config, stream_mode="updates")
        try:
            async for update in stream:
                if "tools" in update:
                    assert env.provider.get(clients[0].id) is clients[0]
                    break
        finally:
            await stream.aclose()
    else:
        stream = graph.stream(state, config, stream_mode="updates")
        try:
            for update in stream:
                if "tools" in update:
                    assert env.provider.get(clients[0].id) is clients[0]
                    break
        finally:
            stream.close()
    assert len(clients) == 1 and clients[0].id in env.provider._warm_pool


def test_nested_ownerless_graph_releases_its_own_client(lazy_aio_env):
    provider = lazy_aio_env.provider

    def identify(runtime: ToolRuntime) -> str:
        return ensure_sandbox_initialized(runtime).id

    child = _agent_calling_tool(StructuredTool.from_function(identify, description="Read the sandbox ID."))
    state = {"messages": [HumanMessage(content="Use the sandbox.")]}

    def delegate(runtime: ToolRuntime) -> str:
        parent = ensure_sandbox_initialized(runtime)
        result = child.invoke(state, config={"configurable": {"thread_id": "nested-child"}})
        child_id = result["sandbox"]["sandbox_id"]
        assert child_id != parent.id
        assert child_id in provider._warm_pool
        assert provider.get(parent.id) is parent
        return parent.id

    graph = _agent_calling_tool(StructuredTool.from_function(delegate, description="Run a nested graph."))
    result = graph.invoke(state, config={"configurable": {"thread_id": "nested-parent"}})
    assert result["sandbox"]["sandbox_id"] in provider._warm_pool


def test_ownerless_tool_can_reacquire_its_sealed_instance(lazy_aio_env, monkeypatch):
    env = lazy_aio_env
    monkeypatch.setattr(env.backend, "probe_instance", lambda info: "ready")
    monkeypatch.setattr(env.backend, "inspect_runtime", env.backend.running.get)
    clients = []

    def recover(runtime: ToolRuntime) -> str:
        original = ensure_sandbox_initialized(runtime)
        clients.append(original)
        env.backend.running[original.id].container_id = "a" * 64
        original._command_cleanup_failed = True
        env.provider.report_failure(SandboxInstanceRef(original.id, original), SandboxFailureEvidence.SUSPECT)
        replacement = ensure_sandbox_initialized(runtime)
        clients.append(replacement)
        return replacement.id

    graph = _agent_calling_tool(StructuredTool.from_function(recover, description="Recover a quarantined sandbox."))
    graph.invoke({"messages": [HumanMessage(content="Recover the sandbox.")]}, config={"configurable": {"thread_id": "lost-during-tool"}})
    original, replacement = clients
    assert original.id == replacement.id and original is not replacement
    assert replacement.id in env.provider._warm_pool


def test_userdict_context_holds_one_aio_client_across_tool_calls(lazy_aio_env):
    provider = lazy_aio_env.provider
    manager = get_sandbox_lease_manager(provider)
    context = UserDict({"thread_id": "mapping-thread"})
    clients = []

    def sandbox_id(runtime: ToolRuntime[UserDict]) -> str:
        client = ensure_sandbox_initialized(runtime)
        owner = sandbox_lease_owner(runtime.context)
        assert owner is not None and manager.binding_for(owner) == client.id
        clients.append(client)
        return client.id

    tool = StructuredTool.from_function(sandbox_id, description="Get the sandbox ID.")
    graph = _agent_calling_tool(tool, num_calls=2)
    graph.invoke({"messages": [HumanMessage(content="Check the sandbox twice.")]}, context=context)
    first, second = clients
    assert first is second
    assert manager.binding_for(sandbox_lease_owner(context)) is None
    assert first.id in provider._warm_pool


@pytest.mark.anyio
async def test_overlapping_ownerless_graphs_keep_the_shared_client_until_the_last_tool_finishes(lazy_aio_env):
    provider = lazy_aio_env.provider
    entered, finish = asyncio.Event(), asyncio.Event()
    clients = []

    async def use_sandbox(wait: bool, runtime: ToolRuntime) -> str:
        client = await ensure_sandbox_initialized_async(runtime)
        clients.append(client)
        if wait:
            entered.set()
            await finish.wait()
        return client.id

    tool = StructuredTool.from_function(coroutine=use_sandbox, description="Use the sandbox.")
    state = {"messages": [HumanMessage(content="Get the sandbox ID.")]}
    config = {"configurable": {"thread_id": "shared-thread"}}
    first = asyncio.create_task(_agent_calling_tool(tool, wait=True).ainvoke(state, config=config))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        await _agent_calling_tool(tool, wait=False).ainvoke(state, config=config)
        first_client, second_client = clients
        assert second_client is first_client
        assert provider.get(first_client.id) is first_client
        assert first_client.id not in provider._warm_pool
    finally:
        finish.set()
        await asyncio.wait_for(first, timeout=10)
    assert first_client.id in provider._warm_pool


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cancel_at",
    [
        "executor-before-acquire",
        "executor-after-acquire",
        "delegated-executor",
        "delegated-worker-cancel",
        "after-delegation",
        "base-executor",
        "forwarded-arun",
        "after-base-delegation",
        "base-terminal-callback",
        "base-terminal-callback-offload",
        "native-async",
        "native-async-offload",
        "overridden-async",
    ],
)
async def test_ownerless_tool_cancellation_respects_aio_acquisition(lazy_aio_env, monkeypatch, cancel_at):
    provider = lazy_aio_env.provider
    started = asyncio.Event()
    finish_async = asyncio.Event()
    finish_worker, worker_exited = threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    events = []
    hold_worker = cancel_at in {"executor-after-acquire", "delegated-executor", "delegated-worker-cancel", "base-executor", "forwarded-arun"}

    def sync_tool(runtime: ToolRuntime) -> str:
        try:
            if cancel_at == "executor-before-acquire":
                loop.call_soon_threadsafe(started.set)
                assert finish_worker.wait(timeout=10)
            client = ensure_sandbox_initialized(runtime)
            if hold_worker:
                loop.call_soon_threadsafe(started.set)
                assert finish_worker.wait(timeout=10)
            if cancel_at == "delegated-worker-cancel":
                # BaseTool.run emits no end/error callback for CancelledError.
                raise asyncio.CancelledError
            return client.id
        except SandboxRuntimeError:
            events.append("acquire rejected")
            raise
        finally:
            events.append("tool exited")
            worker_exited.set()

    async def async_tool(runtime: ToolRuntime) -> str:
        if cancel_at == "native-async":
            client = await ensure_sandbox_initialized_async(runtime)
        else:
            # A coroutine may offload just acquisition, then wait on the loop.
            client = await asyncio.to_thread(ensure_sandbox_initialized, runtime)
        started.set()
        try:
            await finish_async.wait()
            return client.id
        finally:
            events.append("tool exited")

    class DelegatingTool(StructuredTool):
        async def ainvoke(self, input, config=None, **kwargs):
            result = await super().ainvoke(input)
            if cancel_at == "after-delegation":
                started.set()
            await finish_async.wait()
            return result

    class NativeOverrideTool(StructuredTool):
        async def ainvoke(self, input, config=None, **kwargs):
            content = await async_tool(input["args"]["runtime"])
            return ToolMessage(content=content, tool_call_id=input["id"])

    class DelegatingBaseTool(BaseTool):
        name: str = "sandbox_id"
        description: str = "Hold the sandbox."

        def _run(self, runtime: ToolRuntime) -> str:
            return sync_tool(runtime)

        async def ainvoke(self, input, config=None, **kwargs):
            result = await super().ainvoke(input, config, **kwargs)
            if cancel_at == "after-base-delegation":
                started.set()
            await finish_async.wait()
            return result

    class ForwardingBaseTool(DelegatingBaseTool):
        async def _arun(self, *args, **kwargs):
            return await super()._arun(*args, **kwargs)

    wait_in_callback = cancel_at in {"base-terminal-callback", "base-terminal-callback-offload"}
    if cancel_at == "forwarded-arun":
        tool = ForwardingBaseTool()
    elif cancel_at in {"base-executor", "after-base-delegation"} or wait_in_callback:
        tool = DelegatingBaseTool()
    else:
        tool_class = {"delegated-executor": DelegatingTool, "delegated-worker-cancel": DelegatingTool, "after-delegation": DelegatingTool, "overridden-async": NativeOverrideTool}.get(cancel_at, StructuredTool)
        tool = tool_class.from_function(sync_tool, coroutine=async_tool if cancel_at in {"native-async", "native-async-offload"} else None, description="Hold the sandbox.")
    release = provider.release_instance
    cancellation_handled = asyncio.Event()
    cancel_worker = sandbox_lease._ToolLease._cancel_worker

    def record_worker_fence(lease):
        admitted = cancel_worker(lease)
        cancellation_handled.set()
        return admitted

    def record_release(ref):
        events.append("release")
        loop.call_soon_threadsafe(cancellation_handled.set)
        return release(ref)

    monkeypatch.setattr(sandbox_lease._ToolLease, "_cancel_worker", record_worker_fence)
    monkeypatch.setattr(provider, "release_instance", record_release)
    # Cancel the task executing the middleware directly so its next turn
    # delivers cancellation while the executor thread is still held.
    wrapping = loop.create_future()
    awrap = SandboxMiddleware.awrap_tool_call

    async def capture_tool_task(self, request, handler):
        wrapping.set_result(asyncio.current_task())
        return await awrap(self, request, handler)

    monkeypatch.setattr(SandboxMiddleware, "awrap_tool_call", capture_tool_task)

    class WaitingCallback(AsyncCallbackHandler):
        run_inline = True

        async def on_tool_end(self, output, **kwargs):
            assert worker_exited.is_set()

            def telemetry():
                loop.call_soon_threadsafe(started.set)
                assert finish_worker.wait(timeout=20)

            try:
                if cancel_at == "base-terminal-callback-offload":
                    await asyncio.to_thread(telemetry)
                else:
                    started.set()
                    await finish_async.wait()
            except asyncio.CancelledError:
                events.append("callback cancelled")
                raise

    graph = _agent_calling_tool(tool)
    config = {"configurable": {"thread_id": "cancel-thread"}}
    if wait_in_callback:
        config["callbacks"] = [WaitingCallback()]
    run = asyncio.create_task(graph.ainvoke({"messages": [HumanMessage(content="Use the sandbox.")]}, config=config))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        task = wrapping.result()
        task.cancel()
        run.cancel()
        if hold_worker:
            # BaseTool.arun uses another task for _arun: wait until either the
            # cancellation fence ran or lease cleanup started.
            await asyncio.wait_for(cancellation_handled.wait(), timeout=10)
            task.cancel()
            await asyncio.sleep(0)  # Deliver repeated cancellation while the worker is still held.
            assert not events
            finish_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(run), timeout=10)
        if cancel_at == "executor-before-acquire":
            finish_worker.set()
            assert await asyncio.to_thread(worker_exited.wait, 10)
            assert events == ["acquire rejected", "tool exited"]
            assert not lazy_aio_env.backend.created
        else:
            expected = ["tool exited", "callback cancelled", "release"] if wait_in_callback else ["tool exited", "release"]
            assert events == expected
            assert provider._warm_pool
    finally:
        finish_worker.set()
        finish_async.set()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("offload", [False, True], ids=["on-loop", "admitted-worker"])
async def test_native_tool_can_handle_its_own_cancellation(lazy_aio_env, monkeypatch, offload):
    entered, finish, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finish_worker = threading.Event()
    loop = asyncio.get_running_loop()
    middleware_task = loop.create_future()
    release = Mock(wraps=lazy_aio_env.provider.release_instance)
    cancel_worker = sandbox_lease._ToolLease._cancel_worker

    def record_close(lease):
        closing.set()
        return cancel_worker(lease)

    def record_release(ref):
        result = release(ref)
        loop.call_soon_threadsafe(closing.set)
        return result

    monkeypatch.setattr(sandbox_lease._ToolLease, "_cancel_worker", record_close)
    monkeypatch.setattr(lazy_aio_env.provider, "release_instance", record_release)

    class CaptureToolTask(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            middleware_task.set_result(asyncio.current_task())
            return await handler(request)

    async def use(runtime: ToolRuntime) -> str:
        def work():
            ensure_sandbox_initialized(runtime)
            loop.call_soon_threadsafe(entered.set)
            assert finish_worker.wait(timeout=20)

        try:
            if offload:
                await asyncio.to_thread(work)
            else:
                await ensure_sandbox_initialized_async(runtime)
                entered.set()
                await finish.wait()
        except asyncio.CancelledError:
            return "handled cancellation"
        return "completed"

    tool = StructuredTool.from_function(coroutine=use, description="Handle cancellation.")
    graph = _agent_calling_tool(tool, runtime_middlewares=[CaptureToolTask(), SandboxMiddleware()])
    run = asyncio.create_task(graph.ainvoke({"messages": [HumanMessage(content="Use the tool.")]}, config={"configurable": {"thread_id": "native-cancellation"}}))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        middleware_task.result().cancel()
        if offload:
            await asyncio.wait_for(closing.wait(), 10)
            release.assert_not_called()
            finish_worker.set()
        result = await asyncio.wait_for(asyncio.shield(run), 10)
        assert [message.content for message in result["messages"] if isinstance(message, ToolMessage)] == ["handled cancellation"]
        release.assert_called_once()
        assert lazy_aio_env.provider._warm_pool
    finally:
        finish.set()
        finish_worker.set()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


@pytest.mark.anyio
async def test_cancelled_sync_tool_stops_only_its_own_aio_shell_command(lazy_aio_env, monkeypatch):
    loop = asyncio.get_running_loop()
    submit = Mock(wraps=loop.run_in_executor)
    monkeypatch.setattr(loop, "run_in_executor", submit)
    polling = threading.Event()
    finish = threading.Event()
    background_started = threading.Event()
    finish_background_tool = threading.Event()
    commands = {}
    owners = []
    stopped = []

    def transport(request):
        path = request.url.path
        payload = json.loads(request.content) if request.content else {}
        session = payload.get("id", "default")
        if path == "/v1/shell/exec":
            command = commands[session] = payload["command"]
            if command.startswith("python3 -c "):
                stopped.append(shlex.split(command)[-1])
            else:
                owners.append(command.split("DEERFLOW_COMMAND_OWNER=", 1)[1].split(";", 1)[0])
            data = {"session_id": session, "command": command, "status": "running"}
        elif path == "/v1/shell/wait":
            running = commands[session].endswith("sleep 600")
            if running:
                polling.set()
                running = not finish.wait(0.05)
            data = {"status": "running" if running else "completed"}
        elif path == "/v1/shell/view":
            data = {"session_id": session, "status": "completed", "exit_code": 0, "output": '{"remaining":0}', "console": [{"ps1": "$ ", "command": commands[session], "output": "started"}]}
        elif path == "/v1/shell/sessions/create":
            data = {"session_id": session, "working_dir": "/mnt/user-data/workspace"}
        else:
            assert request.method == "DELETE" and path.startswith("/v1/shell/sessions/")
            data = None
        return httpx.Response(200, json={"success": True, "data": data})

    _mock_aio_transport(monkeypatch, transport)

    def sync_bash(command: str, runtime: ToolRuntime) -> str:
        result = bash_tool.func(runtime, command)
        if command.endswith("&"):
            assert result == "started"
            background_started.set()
            assert finish_background_tool.wait(20)
        return result

    tool = StructuredTool.from_function(sync_bash, description="Run a shell command.")
    state = {"messages": [HumanMessage(content="Run the command.")]}
    config = {"configurable": {"thread_id": "shared-shell"}}
    previous = asyncio.create_task(_agent_calling_tool(tool, command="sleep 600 &").ainvoke(state, config=config))
    run = None
    try:
        assert await asyncio.to_thread(background_started.wait, 5)
        run = asyncio.create_task(_agent_calling_tool(tool, command="sleep 600").ainvoke(state, config=config))
        assert await asyncio.to_thread(polling.wait, 5)
        # Unrelated tasks using this loop keep their original work items.
        assert await loop.run_in_executor(None, str, "unrelated") == "unrelated"
        submit.assert_any_call(None, str, "unrelated")
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(run), timeout=5)
        previous_owner, cancelled_owner = owners
        assert previous_owner != cancelled_owner
        assert stopped == [cancelled_owner]
        assert not lazy_aio_env.provider._warm_pool
        finish_background_tool.set()
        result = await asyncio.wait_for(previous, timeout=5)
        assert any(isinstance(message, ToolMessage) and message.content == "started" for message in result["messages"])
        assert lazy_aio_env.provider._warm_pool
        assert loop.run_in_executor is submit
    finally:
        finish.set()
        finish_background_tool.set()
        if run is not None:
            await asyncio.gather(run, return_exceptions=True)
        await asyncio.gather(previous, return_exceptions=True)


@pytest.mark.anyio
async def test_ownerless_graph_cancels_a_queued_executor_submission(lazy_aio_env, monkeypatch):
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    queued = asyncio.Event()
    unblock_pool = threading.Event()
    called = threading.Event()
    route_tool = ContextVar("test_route_tool", default=False)

    class QueueTool(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            token = route_tool.set(True)
            try:
                return await handler(request)
            finally:
                route_tool.reset(token)

    def use(runtime: ToolRuntime) -> str:
        called.set()
        return ensure_sandbox_initialized(runtime).id

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(unblock_pool.wait, 20)

        def route_submission(executor, func, *args):
            if route_tool.get() and executor is None:
                queued.set()
                executor = pool
            return submit(executor, func, *args)

        monkeypatch.setattr(loop, "run_in_executor", route_submission)
        tool = StructuredTool.from_function(use, description="Acquire the sandbox.")
        graph = _agent_calling_tool(tool, downstream_middleware=[QueueTool()])
        task = asyncio.create_task(graph.ainvoke({"messages": [HumanMessage(content="Use the tool.")]}, config={"configurable": {"thread_id": "queued"}}))
        try:
            await asyncio.wait_for(queued.wait(), 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 10)
            assert loop.run_in_executor is route_submission
        finally:
            unblock_pool.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert not called.is_set()
    assert not lazy_aio_env.backend.created


@pytest.mark.anyio
@pytest.mark.parametrize("prepare_sandbox", [False, True])
async def test_cancellation_before_executor_dispatch_does_not_run_the_tool(lazy_aio_env, prepare_sandbox):
    entered, proceed, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    called = Mock()
    requested_tools = []

    class Gate(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            requested_tools.append(request.tool)
            if prepare_sandbox:
                await ensure_sandbox_initialized_async(request.runtime)
            entered.set()
            try:
                await proceed.wait()
            finally:
                exited.set()
            return await handler(request)

    def sync_tool() -> str:
        called()
        return "executed"

    tool = StructuredTool.from_function(sync_tool, description="Execute after approval.")
    graph = _agent_calling_tool(tool, downstream_middleware=[Gate()])
    run = asyncio.create_task(graph.ainvoke({"messages": [HumanMessage(content="Use the tool.")]}, config={"configurable": {"thread_id": "preparation"}}))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(run), timeout=10)
        assert exited.is_set()
        assert requested_tools[0] is tool
        called.assert_not_called()
        assert bool(lazy_aio_env.provider._warm_pool) == prepare_sandbox
    finally:
        proceed.set()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
