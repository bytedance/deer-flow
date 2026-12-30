"""Tests for native computer_* tools, assembly gates, and data-isolation invariants."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from app.gateway.share_snapshot import project_message
from deerflow.community.cua import tools as cua_tools_module
from deerflow.community.cua.installer import CuaInstallError, InstalledDriver
from deerflow.community.cua.tools import build_computer_tools
from deerflow.computer import get_computer_session_manager, reset_computer_session_manager
from deerflow.computer import session as session_module
from deerflow.computer.backend import Frame, Observation
from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.computer.fake import FakeComputerBackend
from deerflow.computer.middleware import COMPUTER_OBSERVATION_SNAPSHOT_ID_KEY
from deerflow.computer.session import ComputerSessionManager, session_key_from_context
from deerflow.config import paths as paths_module
from deerflow.config.app_config import AppConfig
from deerflow.config.computer_use_config import (
    ComputerLeaseConfig,
    ComputerLocalAppGrant,
    ComputerLocalDriverConfig,
    ComputerRemoteConfig,
    ComputerUseConfig,
)
from deerflow.config.deployment_config import DeploymentConfig
from deerflow.config.hitl_approval_config import HitlApprovalConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.paths import Paths
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
from deerflow.tools import get_available_tools


@pytest.fixture(autouse=True)
def _clean_env_and_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    reset_computer_session_manager()
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("DEER_FLOW_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)
    monkeypatch.setattr(paths_module, "_paths", Paths(tmp_path / "home"))
    try:
        yield
    finally:
        reset_computer_session_manager()


def _make_runtime(
    *,
    user_id: str = "user-1",
    thread_id: str = "thread-1",
    incarnation: str | None = "inc-1",
    is_subagent: bool = False,
    non_interactive: bool = False,
) -> Any:
    context: dict[str, Any] = {
        "user_id": user_id,
        "thread_id": thread_id,
        THREAD_INCARNATION_CONTEXT_KEY: incarnation,
    }
    if is_subagent:
        context["is_subagent"] = True
    if non_interactive:
        context["non_interactive"] = True
    return SimpleNamespace(context=context, config={}, server_info=None)


def _make_config(
    *,
    enabled: bool = True,
    backend: str = "remote_cua",
    base_url: str | None = "https://desktop.internal:3211",
    hitl_enabled: bool = True,
    always_ask_tools: list[str] | None = None,
    default_ttl_minutes: int = 15,
    max_ttl_minutes: int = 60,
    allow_agent_install: bool = False,
    apps: list[ComputerLocalAppGrant] | None = None,
    secrets: dict[str, str] | None = None,
):
    return AppConfig(
        models=[
            ModelConfig(
                name="test-vision",
                display_name="test-vision",
                description=None,
                use="langchain_openai:ChatOpenAI",
                model="test-vision",
                supports_thinking=False,
                supports_vision=True,
            )
        ],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        hitl_approval=HitlApprovalConfig(
            enabled=hitl_enabled,
            always_ask_tools=["computer_session_start"] if always_ask_tools is None else always_ask_tools,
        ),
        computer_use=ComputerUseConfig(
            enabled=enabled,
            backend=backend,
            lease=ComputerLeaseConfig(default_ttl_minutes=default_ttl_minutes, max_ttl_minutes=max_ttl_minutes),
            remote=ComputerRemoteConfig(base_url=base_url),
            local_driver=ComputerLocalDriverConfig(
                allow_agent_install=allow_agent_install,
                apps=apps or [],
            ),
            secrets=secrets or {},
        ),
        deployment=DeploymentConfig(multi_instance=False),
    )


def _by_name(tools: list[Any]) -> dict[str, Any]:
    return {tool_obj.name: tool_obj for tool_obj in tools}


def _observe_json(result: ToolMessage | str) -> dict[str, Any]:
    assert isinstance(result, ToolMessage)
    parsed = json.loads(result.content)
    if "snapshot_id" in parsed:
        assert result.additional_kwargs.get(COMPUTER_OBSERVATION_SNAPSHOT_ID_KEY) == parsed["snapshot_id"]
    else:
        assert COMPUTER_OBSERVATION_SNAPSHOT_ID_KEY not in (result.additional_kwargs or {})
    return parsed


def test_build_computer_tools_four_tiers_and_install_gating(monkeypatch: pytest.MonkeyPatch):
    # 1. Disabled -> []
    assert build_computer_tools(_make_config(enabled=False), accepts_images=True, groups=None) == []

    # 2. Explicit groups without "computer" -> []
    assert build_computer_tools(_make_config(), accepts_images=True, groups=["file:read"]) == []

    # 3. HITL disabled -> only computer_setup_status
    blocked_tools = build_computer_tools(_make_config(hitl_enabled=False), accepts_images=True, groups=None)
    assert [t.name for t in blocked_tools] == ["computer_setup_status"]

    # 4. Ready remote -> 10 tools
    remote_tools = build_computer_tools(_make_config(), accepts_images=True, groups=["computer"])
    assert set(_by_name(remote_tools)) == {
        "computer_setup_status",
        "computer_session_start",
        "computer_observe",
        "computer_click",
        "computer_type",
        "computer_key",
        "computer_scroll",
        "computer_drag",
        "computer_request_takeover",
        "computer_session_close",
    }

    # Local with allow_agent_install=True in multi-user mode -> no computer_install
    local_cfg = _make_config(
        backend="local_cua_driver",
        allow_agent_install=True,
        always_ask_tools=["computer_session_start", "computer_install"],
    )
    assert "computer_install" not in _by_name(build_computer_tools(local_cfg, accepts_images=True, groups=None))

    # Local with allow_agent_install=True in single-user local mode -> includes computer_install
    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    local_tools = _by_name(build_computer_tools(local_cfg, accepts_images=True, groups=None))
    assert "computer_install" in local_tools


def test_get_available_tools_default_omits_computer_tools():
    cfg = _make_config()
    tools = get_available_tools(app_config=cfg, include_mcp=False, subagent_enabled=False)
    assert not any(t.name.startswith("computer_") for t in tools)


@pytest.mark.parametrize(
    "case",
    ["subagent", "bootstrap", "hitl_disabled_resume_escape", "non_interactive"],
)
def test_assemble_lead_agent_excludes_computer_tools_on_restricted_paths(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
):
    from deerflow.agents.lead_agent import agent as lead_agent_module
    from deerflow.agents.lead_agent.agent import assemble_lead_agent

    app_config = _make_config()
    captured_tools: list[list[Any]] = []

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: SimpleNamespace(_llm_type="openai-chat"))
    monkeypatch.setattr(lead_agent_module, "apply_prompt_template", lambda **kwargs: "prompt")

    def _fake_create_agent(**kwargs):
        captured_tools.append(list(kwargs.get("tools", [])))
        return kwargs

    monkeypatch.setattr(lead_agent_module, "create_agent", _fake_create_agent)

    runnable_config: dict[str, Any] = {"configurable": {"thread_id": "t-gate"}}
    if case == "subagent":
        runnable_config["configurable"]["is_subagent"] = True
    elif case == "bootstrap":
        runnable_config["configurable"]["is_bootstrap"] = True
    elif case == "hitl_disabled_resume_escape":
        runnable_config["context"] = {"_hitl_disabled_resume_escape": True}
    elif case == "non_interactive":
        runnable_config["context"] = {"non_interactive": True}

    assemble_lead_agent(runnable_config, app_config=app_config)
    assert len(captured_tools) == 1
    assert not any(tool_obj.name.startswith("computer_") for tool_obj in captured_tools[0])


@pytest.mark.asyncio
async def test_session_start_gates_ttl_defaults_clamping_and_renewal(monkeypatch: pytest.MonkeyPatch):
    cfg = _make_config(default_ttl_minutes=10, max_ttl_minutes=30)
    created: list[FakeComputerBackend] = []

    def _fake_create(_config, _cfg, _lease):
        b = FakeComputerBackend(name="remote_cua", target_id="https://desktop.internal:3211")
        created.append(b)
        return b

    monkeypatch.setattr(cua_tools_module, "_create_backend", _fake_create)
    tools = _by_name(build_computer_tools(cfg, accepts_images=True, groups=None))
    start = tools["computer_session_start"]

    # Subagent forbidden
    res_sub = json.loads(await start.coroutine(runtime=_make_runtime(is_subagent=True)))
    assert res_sub["code"] == "SUBAGENT_FORBIDDEN"
    assert created == []

    # Non-interactive forbidden
    res_ni = json.loads(await start.coroutine(runtime=_make_runtime(non_interactive=True)))
    assert res_ni["code"] == "NON_INTERACTIVE"

    # Legacy incarnation (None) rejected
    res_leg = json.loads(await start.coroutine(runtime=_make_runtime(incarnation=None)))
    assert res_leg["code"] == "THREAD_CONTEXT_MISSING"

    # Backend mismatch
    res_mis = json.loads(await start.coroutine(runtime=_make_runtime(), backend="local_cua_driver"))
    assert res_mis["code"] == "BACKEND_NOT_CONFIGURED"

    # Default TTL (10 min -> 600s)
    res_ok = json.loads(await start.coroutine(runtime=_make_runtime()))
    assert res_ok == {
        "status": "started",
        "backend": "remote_cua",
        "scope": "full",
        "lease_expires_in_seconds": 600,
        "human_takeover": True,
    }
    assert len(created) == 1 and created[0].opened is True

    # Clamp ttl_minutes=60 to max_ttl_minutes=30 -> 1800s and renew existing session
    res_renew = json.loads(await start.coroutine(runtime=_make_runtime(), ttl_minutes=60, scope="observe_only"))
    assert res_renew["status"] == "renewed"
    assert res_renew["lease_expires_in_seconds"] == 1800
    assert res_renew["scope"] == "observe_only"
    assert len(created) == 1


@pytest.mark.asyncio
async def test_observe_never_leaks_sentinels_into_tool_message_or_share_and_respects_vision(monkeypatch: pytest.MonkeyPatch):
    cfg = _make_config()
    fake_backend = FakeComputerBackend(
        name="remote_cua",
        target_id="https://desktop.internal:3211",
        observations=[
            Observation(
                kind="window",
                text="[0] Button SENTINEL_AX in SENTINEL_TITLE from SENTINEL_APP",
                element_count=1,
                truncated=False,
                frame=Frame(data=b"SENTINEL_PX_BYTES", mime_type="image/png", width=100, height=50),
                window_id=7,
                backend_ref="s0000abcd",
            ),
            Observation(
                kind="window",
                text="[0] Text only",
                element_count=1,
                truncated=False,
                frame=None,
                window_id=7,
                backend_ref="s0000abce",
            ),
        ],
    )
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: fake_backend)
    rt = _make_runtime()

    tools_vision = _by_name(build_computer_tools(cfg, accepts_images=True, groups=None))
    await tools_vision["computer_session_start"].coroutine(runtime=rt)

    tool_msg = await tools_vision["computer_observe"].coroutine(
        runtime=rt,
        tool_call_id="tc_obs_1",
        window_id=7,
        include_screenshot=True,
    )
    parsed = _observe_json(tool_msg)
    raw_result = tool_msg.content
    assert isinstance(raw_result, str)
    assert parsed["kind"] == "window"
    assert parsed["screenshot"] == "attached"
    assert parsed["elements_addressable"] is True

    dumped_json = tool_msg.model_dump_json()
    projected = project_message(tool_msg.model_dump(), 0)
    projected_str = json.dumps(projected)

    for sentinel in ("SENTINEL_AX", "SENTINEL_TITLE", "SENTINEL_APP", "SENTINEL_PX", "s0000abcd"):
        assert sentinel not in raw_result
        assert sentinel not in dumped_json
        assert sentinel not in projected_str

    hidden_injection = HumanMessage(
        id="computer-observation-context:abc",
        content=[{"type": "text", "text": "SENTINEL_AX"}],
        additional_kwargs={"hide_from_ui": True, "deerflow_computer_observation_context": True},
    )
    assert project_message(hidden_injection.model_dump(), 1) is None

    # Non-vision model -> backend receives include_screenshot=False and result reports unavailable_model
    tools_novision = _by_name(build_computer_tools(cfg, accepts_images=False, groups=None))
    raw_nv = await tools_novision["computer_observe"].coroutine(
        runtime=rt,
        tool_call_id="tc_obs_2",
        window_id=7,
        include_screenshot=True,
    )
    assert _observe_json(raw_nv)["screenshot"] == "unavailable_model"
    observe_calls = [req for name, req in fake_backend.calls if name == "observe"]
    assert observe_calls[-1].include_screenshot is False


@pytest.mark.asyncio
async def test_actions_validation_concurrency_takeover_invalidation_scroll_and_close(monkeypatch: pytest.MonkeyPatch):
    cfg = _make_config()
    act_entered = asyncio.Event()
    act_release = asyncio.Event()
    block_next_act = False

    class _GatedFakeBackend(FakeComputerBackend):
        async def act(self, request):
            if block_next_act:
                act_entered.set()
                await act_release.wait()
            return await super().act(request)

    fake_backend = _GatedFakeBackend(
        name="remote_cua",
        target_id="https://desktop.internal:3211",
        observations=[
            Observation(kind="window", text="[0] Btn", element_count=1, truncated=False, frame=None, window_id=5, backend_ref=None),
            Observation(
                kind="window",
                text="[0] Btn",
                element_count=1,
                truncated=False,
                frame=Frame(data=b"PNG", mime_type="image/png", width=10, height=10),
                window_id=5,
                backend_ref="s1234",
            ),
        ],
    )
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: fake_backend)
    rt = _make_runtime()
    tools = _by_name(build_computer_tools(cfg, accepts_images=True, groups=None))

    # Start with observe_only scope -> action denied
    await tools["computer_session_start"].coroutine(runtime=rt, scope="observe_only")
    obs1 = _observe_json(await tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc1", window_id=5))
    res_scope = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id=obs1["snapshot_id"], element_index=0))
    assert res_scope["code"] == "SCOPE_DENIED"

    # Renew to full scope
    await tools["computer_session_start"].coroutine(runtime=rt, scope="full")

    # backend_ref is None -> ELEMENTS_UNAVAILABLE; frame is None -> SCREENSHOT_REQUIRED
    res_el = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id=obs1["snapshot_id"], element_index=0))
    assert res_el["code"] == "ELEMENTS_UNAVAILABLE"
    res_px = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id=obs1["snapshot_id"], x=1.0, y=2.0))
    assert res_px["code"] == "SCREENSHOT_REQUIRED"
    res_drag = json.loads(await tools["computer_drag"].coroutine(runtime=rt, snapshot_id=obs1["snapshot_id"], from_x=1.0, from_y=2.0, to_x=3.0, to_y=4.0))
    assert res_drag["code"] == "SCREENSHOT_REQUIRED"

    # Stale snapshot_id rejected
    res_stale = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id="obs_wrong", element_index=0))
    assert res_stale["code"] == "STALE_SNAPSHOT"

    # Observe with screenshot and addressable elements
    obs2 = _observe_json(await tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc2", window_id=5, include_screenshot=True))
    snap2 = obs2["snapshot_id"]

    # Scroll three target forms: element, pixel, whole window
    assert json.loads(await tools["computer_scroll"].coroutine(runtime=rt, snapshot_id=snap2, direction="down", element_index=0))["status"] == "ok"
    assert json.loads(await tools["computer_scroll"].coroutine(runtime=rt, snapshot_id=snap2, direction="up", x=5.0, y=5.0))["status"] == "ok"
    assert json.loads(await tools["computer_scroll"].coroutine(runtime=rt, snapshot_id=snap2, direction="left"))["status"] == "ok"

    # Concurrent second action returns CONTROLLER_BUSY with controller="agent"
    block_next_act = True
    t1 = asyncio.create_task(tools["computer_click"].coroutine(runtime=rt, snapshot_id=snap2, element_index=0))
    await act_entered.wait()
    res_busy = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id=snap2, element_index=0))
    assert res_busy["code"] == "CONTROLLER_BUSY"
    assert res_busy["controller"] == "agent"
    act_release.set()
    block_next_act = False
    assert json.loads(await t1)["status"] == "ok"

    # Backend ACTION_REFUSED surfaces cleanly
    fake_backend.action_outcomes.append(ComputerError(ComputerErrorCode.ACTION_REFUSED))
    res_refused = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id=snap2, element_index=0))
    assert res_refused["code"] == "ACTION_REFUSED"

    # Human takeover + release invalidates snapshot; act is not called
    manager = get_computer_session_manager()
    from deerflow.computer.session import ComputerSessionKey

    session = manager.peek(ComputerSessionKey("user-1", "thread-1", "inc-1"))
    assert session is not None
    session.controller.acquire_human("viewer-1")
    session.controller.release_human("viewer-1")
    calls_before = len(fake_backend.calls)
    res_after_takeover = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id=snap2, element_index=0))
    assert res_after_takeover["code"] == "STALE_SNAPSHOT"
    assert len(fake_backend.calls) == calls_before

    # Session close is idempotent
    assert json.loads(await tools["computer_session_close"].coroutine(runtime=rt)) == {"closed": True}
    assert json.loads(await tools["computer_session_close"].coroutine(runtime=rt)) == {"closed": False}


@pytest.mark.asyncio
async def test_setup_status_and_install_tool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    cfg = _make_config(
        backend="local_cua_driver",
        allow_agent_install=True,
        always_ask_tools=["computer_session_start", "computer_install"],
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
    )
    tools = _by_name(build_computer_tools(cfg, accepts_images=True, groups=None))
    rt = _make_runtime()

    status_json = json.loads(await tools["computer_setup_status"].coroutine(runtime=rt))
    assert status_json["enabled"] is True
    assert status_json["backend"] == "local_cua_driver"
    assert status_json["driver"]["pinned_version"] == "0.68.0"
    assert status_json["install"] == {"allowed": True, "tool": "computer_install"}
    assert status_json["session"] == {"active": False, "controller": None, "lease_expires_in_seconds": None}

    install_tool = tools["computer_install"]
    assert json.loads(await install_tool.coroutine(runtime=_make_runtime(is_subagent=True)))["code"] == "SUBAGENT_FORBIDDEN"
    assert json.loads(await install_tool.coroutine(runtime=_make_runtime(non_interactive=True)))["code"] == "NON_INTERACTIVE"

    # Install failure maps to INSTALL_FAILED
    monkeypatch.setattr(
        cua_tools_module,
        "install_cua_driver",
        lambda: (_ for _ in ()).throw(CuaInstallError("DOWNLOAD_FAILED", "network down")),
    )
    assert json.loads(await install_tool.coroutine(runtime=rt))["code"] == "INSTALL_FAILED"

    # Install success path
    monkeypatch.setattr(
        cua_tools_module,
        "install_cua_driver",
        lambda: InstalledDriver(version="0.68.0", site_dir=tmp_path / "site", sha256="a" * 64),
    )
    ok = json.loads(await install_tool.coroutine(runtime=rt))
    assert ok["installed"] is True
    assert ok["version"] == "0.68.0"
    assert "permissions" in ok

    # Refused when auth is re-enabled at runtime
    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    assert json.loads(await install_tool.coroutine(runtime=rt))["code"] == "INSTALL_REFUSED"


@pytest.mark.asyncio
async def test_non_interactive_run_cannot_reuse_active_interactive_lease_even_with_allow_tools(
    monkeypatch: pytest.MonkeyPatch,
):
    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import MemorySaver

    from deerflow.agents.lead_agent import agent as lead_agent_module
    from deerflow.agents.lead_agent.agent import assemble_lead_agent
    from deerflow.approvals.middleware import ToolApprovalMiddleware
    from deerflow.computer.middleware import ComputerObservationMiddleware

    cfg = _make_config(always_ask_tools=["computer_session_start"])
    cfg.hitl_approval.allow_tools = ["computer_observe", "computer_click"]

    fake_backend = FakeComputerBackend(
        name="remote_cua",
        target_id="https://desktop.internal:3211",
        observations=[
            Observation(
                kind="window",
                text="[0] Submit",
                element_count=1,
                truncated=False,
                frame=Frame(data=b"PNG", mime_type="image/png", width=10, height=10),
                window_id=9,
                backend_ref="s99",
            )
        ],
    )
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: fake_backend)

    # Start session and record an observation in an interactive run
    interactive_rt = _make_runtime()
    tools = _by_name(build_computer_tools(cfg, accepts_images=True, groups=None))
    await tools["computer_session_start"].coroutine(runtime=interactive_rt)
    obs_res = _observe_json(await tools["computer_observe"].coroutine(runtime=interactive_rt, tool_call_id="tc_ok", window_id=9))
    snap_id = obs_res["snapshot_id"]

    # (a) assemble_lead_agent omits all computer_* tools for non-interactive runs
    captured_tools: list[list[Any]] = []
    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: cfg)
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: SimpleNamespace(_llm_type="openai-chat"))
    monkeypatch.setattr(lead_agent_module, "apply_prompt_template", lambda **kwargs: "prompt")
    monkeypatch.setattr(
        lead_agent_module,
        "create_agent",
        lambda **kwargs: captured_tools.append(list(kwargs.get("tools", []))) or kwargs,
    )
    assemble_lead_agent({"configurable": {"thread_id": "thread-1"}, "context": {"non_interactive": True}}, app_config=cfg)
    assert len(captured_tools) == 1
    assert not any(t.name.startswith("computer_") for t in captured_tools[0])

    # (b) Even behind real ToolApprovalMiddleware with allow_tools in a compiled graph,
    # non-interactive observe/action return NON_INTERACTIVE and ComputerObservationMiddleware skips injection
    class _BindableFakeChatModel(GenericFakeChatModel):
        def bind_tools(self, bound_tools, **kwargs):
            _ = (bound_tools, kwargs)
            return self

    approval_mw = ToolApprovalMiddleware(cfg.hitl_approval, app_config=cfg)
    obs_mw = ComputerObservationMiddleware(supports_vision=True)
    calls_before = len(fake_backend.calls)
    ni_ctx = {
        "user_id": "user-1",
        "thread_id": "thread-1",
        THREAD_INCARNATION_CONTEXT_KEY: "inc-1",
        "non_interactive": True,
    }

    model = _BindableFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"id": "tc_ni_obs", "name": "computer_observe", "args": {"window_id": 9}}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "tc_ni_click", "name": "computer_click", "args": {"snapshot_id": snap_id, "element_index": 0}},
                    ],
                ),
                AIMessage(content="cannot operate desktop in non-interactive run"),
            ]
        )
    )
    agent = create_agent(
        model=model,
        tools=[tools["computer_observe"], tools["computer_click"]],
        middleware=[approval_mw, obs_mw],
        checkpointer=MemorySaver(),
        context_schema=dict,
    )
    out = await agent.ainvoke(
        {"messages": [HumanMessage(content="scheduled check")]},
        config={"configurable": {"thread_id": "thread-1"}},
        context=ni_ctx,
    )
    tool_messages = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 2
    assert json.loads(tool_messages[0].content)["code"] == "NON_INTERACTIVE"
    assert json.loads(tool_messages[1].content)["code"] == "NON_INTERACTIVE"
    assert len(fake_backend.calls) == calls_before


@pytest.mark.asyncio
async def test_observe_records_pre_observe_epoch_when_invalidated_mid_flight(monkeypatch: pytest.MonkeyPatch):
    cfg = _make_config()
    manager = get_computer_session_manager()
    from deerflow.computer.session import ComputerSessionKey

    key = ComputerSessionKey("user-1", "thread-1", "inc-1")

    class _InvalidatingObserveBackend(FakeComputerBackend):
        async def observe(self, request):
            session = manager.peek(key)
            assert session is not None
            session.controller.invalidate()
            return await super().observe(request)

    fake_backend = _InvalidatingObserveBackend(
        name="remote_cua",
        target_id="https://desktop.internal:3211",
        observations=[
            Observation(
                kind="window",
                text="[0] Save",
                element_count=1,
                truncated=False,
                frame=None,
                window_id=3,
                backend_ref="s300",
            )
        ],
    )
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: fake_backend)
    rt = _make_runtime()
    tools = _by_name(build_computer_tools(cfg, accepts_images=True, groups=None))
    await tools["computer_session_start"].coroutine(runtime=rt)

    obs_res = _observe_json(await tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc_mid", window_id=3))
    session = manager.peek(key)
    assert session is not None
    assert session.controller.epoch == 1
    assert session.window_snapshot is not None
    assert session.window_snapshot.epoch == 0

    # Action with that snapshot_id must be rejected as STALE_SNAPSHOT
    calls_before = len(fake_backend.calls)
    click_res = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id=obs_res["snapshot_id"], element_index=0))
    assert click_res["code"] == "STALE_SNAPSHOT"
    assert len(fake_backend.calls) == calls_before


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf"), -1.0, -0.001])
def test_coordinate_tools_reject_nan_inf_and_negative_coordinates(bad_value: float):
    from pydantic import ValidationError

    cfg = _make_config()
    tools = _by_name(build_computer_tools(cfg, accepts_images=True, groups=None))

    click_schema = tools["computer_click"].tool_call_schema
    scroll_schema = tools["computer_scroll"].tool_call_schema
    drag_schema = tools["computer_drag"].tool_call_schema

    with pytest.raises(ValidationError):
        click_schema.model_validate({"snapshot_id": "obs_1", "x": bad_value, "y": 10.0})
    with pytest.raises(ValidationError):
        click_schema.model_validate({"snapshot_id": "obs_1", "x": 10.0, "y": bad_value})

    with pytest.raises(ValidationError):
        scroll_schema.model_validate({"snapshot_id": "obs_1", "direction": "down", "x": bad_value, "y": 10.0})
    with pytest.raises(ValidationError):
        scroll_schema.model_validate({"snapshot_id": "obs_1", "direction": "down", "x": 10.0, "y": bad_value})

    for field_name in ("from_x", "from_y", "to_x", "to_y"):
        payload = {"snapshot_id": "obs_1", "from_x": 1.0, "from_y": 2.0, "to_x": 3.0, "to_y": 4.0}
        payload[field_name] = bad_value
        with pytest.raises(ValidationError):
            drag_schema.model_validate(payload)

    # Boundary value 0.0 and finite positive values remain valid
    assert click_schema.model_validate({"snapshot_id": "obs_1", "x": 0.0, "y": 12.5}).x == 0.0
    assert scroll_schema.model_validate({"snapshot_id": "obs_1", "direction": "up", "x": 0.0, "y": 0.0}).x == 0.0
    assert drag_schema.model_validate({"snapshot_id": "obs_1", "from_x": 0.0, "from_y": 0.0, "to_x": 10.0, "to_y": 20.0}).from_x == 0.0


@pytest.mark.asyncio
async def test_session_start_reports_actual_remaining_lease_and_rejects_expired_open(monkeypatch: pytest.MonkeyPatch):
    now = [100.0]
    manager = ComputerSessionManager(clock=lambda: now[0])
    monkeypatch.setattr(session_module, "_manager", manager)

    class _SlowOpenBackend(FakeComputerBackend):
        def __init__(self, delay: float) -> None:
            super().__init__(name="remote_cua", target_id="https://desktop.internal:3211")
            self._delay = delay

        async def open(self) -> None:
            now[0] += self._delay
            await super().open()

    cfg = _make_config()
    tools = _by_name(build_computer_tools(cfg, accepts_images=True, groups=None))
    rt = _make_runtime()

    expired_backend = _SlowOpenBackend(61.0)
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: expired_backend)
    expired_res = json.loads(await tools["computer_session_start"].coroutine(runtime=rt, ttl_minutes=1))
    assert expired_res["code"] == "LEASE_EXPIRED"
    assert expired_backend.closed is True
    assert manager.peek(session_key_from_context(rt)) is None

    slow_backend = _SlowOpenBackend(15.0)
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: slow_backend)
    ok_res = json.loads(await tools["computer_session_start"].coroutine(runtime=rt, ttl_minutes=1))
    assert ok_res["status"] == "started"
    assert ok_res["lease_expires_in_seconds"] == 45
    await manager.close_all()


@pytest.mark.asyncio
async def test_observe_discards_in_flight_result_when_expiry_timer_or_close_ends_session(monkeypatch: pytest.MonkeyPatch):
    now = [100.0]
    manager = ComputerSessionManager(clock=lambda: now[0])
    monkeypatch.setattr(session_module, "_manager", manager)
    cfg = _make_config()
    tools = _by_name(build_computer_tools(cfg, accepts_images=True, groups=None))
    rt = _make_runtime()
    key = session_key_from_context(rt)

    # Case 1: Expiry timer removes session while backend.observe() is suspended.
    started_event = asyncio.Event()
    release_event = asyncio.Event()

    class _SuspendingBackend(FakeComputerBackend):
        async def observe(self, request):
            started_event.set()
            await release_event.wait()
            return Observation(
                kind="window",
                text="[0] Should be discarded",
                element_count=1,
                truncated=False,
                frame=Frame(data=b"DISCARD_ME", mime_type="image/png", width=10, height=10),
                window_id=7,
                backend_ref="s_discard",
            )

    backend1 = _SuspendingBackend(name="remote_cua", target_id="https://desktop.internal:3211")
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: backend1)
    await tools["computer_session_start"].coroutine(runtime=rt, ttl_minutes=1)
    detached_session = manager.peek(key)
    assert detached_session is not None

    observe_task = asyncio.create_task(tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc_inflight_exp", window_id=7, include_screenshot=True))
    await started_event.wait()
    now[0] += 61.0
    manager._on_expiry_timer(key, detached_session)
    assert manager.peek(key) is None
    release_event.set()

    res_expired = _observe_json(await observe_task)
    assert res_expired["code"] == "LEASE_EXPIRED"
    assert "snapshot_id" not in res_expired
    assert detached_session.window_snapshot is None
    assert list(detached_session.frames) == []
    await manager.close_all()

    # Case 2: Explicit session close removes session while backend.observe() is suspended.
    started_event2 = asyncio.Event()
    release_event2 = asyncio.Event()

    class _SuspendingCloseBackend(FakeComputerBackend):
        async def observe(self, request):
            started_event2.set()
            await release_event2.wait()
            return Observation(
                kind="window",
                text="[0] Closed mid observe",
                element_count=1,
                truncated=False,
                frame=Frame(data=b"CLOSED_ME", mime_type="image/png", width=10, height=10),
                window_id=7,
                backend_ref="s_closed",
            )

    backend2 = _SuspendingCloseBackend(name="remote_cua", target_id="https://desktop.internal:3211")
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: backend2)
    await tools["computer_session_start"].coroutine(runtime=rt, ttl_minutes=1)
    detached_session2 = manager.peek(key)
    assert detached_session2 is not None

    observe_task2 = asyncio.create_task(tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc_inflight_close", window_id=7, include_screenshot=True))
    await started_event2.wait()
    await manager.close(key)
    release_event2.set()

    res_closed = _observe_json(await observe_task2)
    assert res_closed["code"] == "NO_SESSION"
    assert "snapshot_id" not in res_closed
    assert detached_session2.window_snapshot is None
    assert list(detached_session2.frames) == []
    await manager.close_all()


@pytest.mark.asyncio
async def test_action_timeout_invalidates_snapshot_and_blocks_blind_retry(monkeypatch: pytest.MonkeyPatch):
    import httpx

    from deerflow.community.cua.driver_calls import ALLOWED_DRIVER_TOOLS
    from deerflow.community.cua.remote_backend import CuaRemoteBackend

    editor_buffer: list[str] = []
    type_attempts = 0

    class _DelayedResponseStream(httpx.AsyncByteStream):
        def __init__(self, body: bytes, delay: float) -> None:
            self._body = body
            self._delay = delay

        async def __aiter__(self):
            await asyncio.sleep(self._delay)
            yield self._body

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal type_attempts
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": name} for name in sorted(ALLOWED_DRIVER_TOOLS)]}})
        if method == "tools/call":
            params = body["params"]
            tool_name = params["name"]
            if tool_name == "list_windows":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [],
                            "structuredContent": {"windows": [{"window_id": 101, "pid": 42, "app_name": "Editor", "title": "Draft"}]},
                        },
                    },
                )
            if tool_name == "get_window_state":
                text = "".join(editor_buffer)
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [],
                            "structuredContent": {
                                "tree_markdown": f"[0] TextArea value={text!r}",
                                "snapshot_id": f"s{len(editor_buffer) + 1}",
                                "returned_element_count": 1,
                            },
                        },
                    },
                )
            if tool_name == "type_text":
                type_attempts += 1
                # Simulated editor applies the write before the response stalls past timeout.
                editor_buffer.append(params["arguments"]["text"])
                payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"content": [], "structuredContent": {"effect": "confirmed"}}}).encode("utf-8")
                if type_attempts == 1:
                    return httpx.Response(200, headers={"content-type": "application/json"}, stream=_DelayedResponseStream(payload, delay=0.5))
                return httpx.Response(200, content=payload, headers={"content-type": "application/json"})
        return httpx.Response(404)

    cfg = _make_config()
    cfg.computer_use.remote.timeout_seconds = 0.1
    remote_backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=0.1,
        session_label="df-write-timeout",
        transport=httpx.MockTransport(_handler),
    )
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: remote_backend)
    rt = _make_runtime()
    tools = _by_name(build_computer_tools(cfg, accepts_images=False, groups=None))
    await tools["computer_session_start"].coroutine(runtime=rt, scope="full")

    obs1 = _observe_json(await tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc_obs_1", window_id=101))
    snap1 = obs1["snapshot_id"]

    # First write applies "Hello" remotely but times out before response arrives.
    timed_out = json.loads(await tools["computer_type"].coroutine(runtime=rt, snapshot_id=snap1, text="Hello", element_index=0))
    assert timed_out["code"] == "BACKEND_UNAVAILABLE"
    assert timed_out["outcome_unknown"] is True
    assert "unknown" in timed_out["error"].lower()
    assert "computer_observe" in timed_out["error"]
    assert "".join(editor_buffer) == "Hello"

    # Blindly retrying with snap1 must fail locally with STALE_SNAPSHOT instead of producing "HelloHello".
    retry_stale = json.loads(await tools["computer_type"].coroutine(runtime=rt, snapshot_id=snap1, text="Hello", element_index=0))
    assert retry_stale["code"] == "STALE_SNAPSHOT"
    assert type_attempts == 1
    assert "".join(editor_buffer) == "Hello"

    # A fresh observation restores a valid snapshot and reveals the editor already contains "Hello".
    obs2 = _observe_json(await tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc_obs_2", window_id=101))
    snap2 = obs2["snapshot_id"]
    assert snap2 != snap1
    session = get_computer_session_manager().peek(session_key_from_context(rt))
    assert session is not None and session.window_snapshot is not None
    assert "value='Hello'" in session.window_snapshot.text

    # Subsequent write with the fresh snapshot succeeds.
    ok_res = json.loads(await tools["computer_type"].coroutine(runtime=rt, snapshot_id=snap2, text=" world", element_index=0))
    assert ok_res["status"] == "ok"
    assert "".join(editor_buffer) == "Hello world"
    await get_computer_session_manager().close_all()


@pytest.mark.asyncio
async def test_action_unexpected_exception_also_invalidates_snapshot(monkeypatch: pytest.MonkeyPatch):
    class _ExplodingActionBackend(FakeComputerBackend):
        async def act(self, request):
            raise RuntimeError("transport broke mid-write")

    cfg = _make_config()
    backend = _ExplodingActionBackend(
        name="remote_cua",
        target_id="https://desktop.internal:3211",
        observations=[
            Observation(kind="window", text="[0] Save", element_count=1, truncated=False, frame=None, window_id=9, backend_ref="s1"),
        ],
    )
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: backend)
    rt = _make_runtime()
    tools = _by_name(build_computer_tools(cfg, accepts_images=False, groups=None))
    await tools["computer_session_start"].coroutine(runtime=rt, scope="full")

    obs = _observe_json(await tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc_obs_err", window_id=9))
    err_res = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id=obs["snapshot_id"], element_index=0))
    assert err_res["code"] == "INTERNAL"
    assert err_res["outcome_unknown"] is True
    assert "computer_observe" in err_res["error"]

    retry_res = json.loads(await tools["computer_click"].coroutine(runtime=rt, snapshot_id=obs["snapshot_id"], element_index=0))
    assert retry_res["code"] == "STALE_SNAPSHOT"
    await get_computer_session_manager().close_all()


SECRET_VALUE = "sentinel-desktop-value-7f3a91"
SECRET_ENV = "CRM_DESKTOP_PASSWORD_TEST"
_SECRET_ALWAYS_ASK = ["computer_session_start", "computer_type_secret"]


def _secret_config(**kwargs: Any):
    return _make_config(
        secrets={"crm_password": SECRET_ENV, "unset_ref": "CRM_UNSET_PASSWORD_TEST"},
        always_ask_tools=_SECRET_ALWAYS_ASK,
        **kwargs,
    )


def test_type_secret_registration_requires_always_ask_and_lists_reference_names():
    # No secrets configured -> tool is not registered.
    assert "computer_type_secret" not in _by_name(build_computer_tools(_make_config(), accepts_images=True, groups=None))

    # Secrets configured without the consent gate -> only the read-only status tool.
    ungated = _make_config(secrets={"crm_password": SECRET_ENV})
    assert [t.name for t in build_computer_tools(ungated, accepts_images=True, groups=None)] == ["computer_setup_status"]

    tools = _by_name(build_computer_tools(_secret_config(), accepts_images=True, groups=None))
    type_secret = tools["computer_type_secret"]
    assert "Configured secret references: crm_password, unset_ref." in type_secret.description
    assert SECRET_ENV not in type_secret.description
    assert set(type_secret.tool_call_schema.model_json_schema()["properties"]) == {"snapshot_id", "secret_ref", "element_index"}


@pytest.mark.asyncio
async def test_type_secret_types_through_backend_and_errors_name_only_the_reference(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv(SECRET_ENV, SECRET_VALUE)
    monkeypatch.delenv("CRM_UNSET_PASSWORD_TEST", raising=False)

    class _FailingActBackend(FakeComputerBackend):
        raise_on_act: Exception | None = None

        async def act(self, request):
            if self.raise_on_act is not None:
                self.calls.append(("act", request))
                raise self.raise_on_act
            return await super().act(request)

    fake_backend = _FailingActBackend(
        name="remote_cua",
        target_id="https://desktop.internal:3211",
        observations=[
            Observation(kind="window", text="[0] Pwd", element_count=1, truncated=False, frame=None, window_id=5, backend_ref=None),
        ],
    )
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: fake_backend)
    rt = _make_runtime()
    tools = _by_name(build_computer_tools(_secret_config(), accepts_images=True, groups=None))
    type_secret = tools["computer_type_secret"]

    def _acts() -> list[Any]:
        return [req for name, req in fake_backend.calls if name == "act"]

    # Restricted runs are refused before any reference lookup.
    assert json.loads(await type_secret.coroutine(runtime=_make_runtime(is_subagent=True), snapshot_id="x", secret_ref="nope"))["code"] == "SUBAGENT_FORBIDDEN"
    assert json.loads(await type_secret.coroutine(runtime=_make_runtime(non_interactive=True), snapshot_id="x", secret_ref="crm_password"))["code"] == "NON_INTERACTIVE"

    # Unknown references fail without a session and name only the reference.
    unknown = json.loads(await type_secret.coroutine(runtime=rt, snapshot_id="x", secret_ref="nope"))
    assert unknown == {"error": "Secret reference 'nope' is not configured.", "code": "SECRET_REF_UNKNOWN"}
    assert json.loads(await type_secret.coroutine(runtime=rt, snapshot_id="x", secret_ref="crm_password"))["code"] == "NO_SESSION"

    # Same lease, scope and snapshot checks as computer_type.
    await tools["computer_session_start"].coroutine(runtime=rt, scope="observe_only")
    snap = _observe_json(await tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc1", window_id=5))["snapshot_id"]
    assert json.loads(await type_secret.coroutine(runtime=rt, snapshot_id=snap, secret_ref="crm_password"))["code"] == "SCOPE_DENIED"
    await tools["computer_session_start"].coroutine(runtime=rt, scope="full")
    assert json.loads(await type_secret.coroutine(runtime=rt, snapshot_id="obs_wrong", secret_ref="crm_password"))["code"] == "STALE_SNAPSHOT"
    assert json.loads(await type_secret.coroutine(runtime=rt, snapshot_id=snap, secret_ref="crm_password", element_index=0))["code"] == "ELEMENTS_UNAVAILABLE"

    # Unset, empty and oversized values fail after the checks and name only the reference.
    unset = json.loads(await type_secret.coroutine(runtime=rt, snapshot_id=snap, secret_ref="unset_ref"))
    assert unset["code"] == "SECRET_UNAVAILABLE"
    assert "'unset_ref'" in unset["error"] and "CRM_UNSET_PASSWORD_TEST" not in unset["error"]
    monkeypatch.setenv("CRM_UNSET_PASSWORD_TEST", "")
    assert json.loads(await type_secret.coroutine(runtime=rt, snapshot_id=snap, secret_ref="unset_ref"))["code"] == "SECRET_UNAVAILABLE"
    monkeypatch.setenv("CRM_UNSET_PASSWORD_TEST", "x" * 2001)
    oversized = json.loads(await type_secret.coroutine(runtime=rt, snapshot_id=snap, secret_ref="unset_ref"))
    assert oversized["code"] == "SECRET_UNAVAILABLE"
    assert "x" * 50 not in oversized["error"]
    for control_value in ("value-from-file\n", "tab\tinside", "carriage\rreturn"):
        monkeypatch.setenv("CRM_UNSET_PASSWORD_TEST", control_value)
        control = json.loads(await type_secret.coroutine(runtime=rt, snapshot_id=snap, secret_ref="unset_ref"))
        assert control["code"] == "SECRET_UNAVAILABLE"
        assert "control character" in control["error"] and control_value.strip() not in control["error"]
    assert _acts() == []

    # Success: the backend receives the resolved value; the result carries none of it.
    raw_ok = await type_secret.coroutine(runtime=rt, snapshot_id=snap, secret_ref="crm_password")
    assert json.loads(raw_ok) == {"status": "ok", "effect": "confirmed", "snapshot_id": snap}
    (act_request,) = _acts()
    assert act_request.kind == "type" and act_request.text == SECRET_VALUE and act_request.window_id == 5
    assert SECRET_VALUE not in repr(act_request)

    # A backend failure whose message echoes the value is logged by type only.
    fake_backend.raise_on_act = RuntimeError(f"upstream rejected {SECRET_VALUE}")
    failed = json.loads(await type_secret.coroutine(runtime=rt, snapshot_id=snap, secret_ref="crm_password"))
    assert failed["code"] == "INTERNAL" and failed["outcome_unknown"] is True
    assert "computer action failed unexpectedly: RuntimeError" in caplog.text

    assert SECRET_VALUE not in caplog.text
    assert SECRET_ENV not in caplog.text


@pytest.mark.asyncio
async def test_observe_redacts_configured_secret_values_from_accessibility_text(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(SECRET_ENV, SECRET_VALUE)
    # A second, shorter secret that the first one contains: longer values must be redacted first.
    assert "desktop" in SECRET_VALUE
    monkeypatch.setenv("CRM_UNSET_PASSWORD_TEST", "desktop")
    fake_backend = FakeComputerBackend(
        name="remote_cua",
        target_id="https://desktop.internal:3211",
        observations=[
            Observation(
                kind="window",
                text=f'[0] textbox "Password" value="{SECRET_VALUE}"\n[1] text "desktop notes"',
                element_count=2,
                truncated=False,
                frame=None,
                window_id=5,
                backend_ref="s1",
            ),
        ],
    )
    monkeypatch.setattr(cua_tools_module, "_create_backend", lambda _c, _cfg, _l: fake_backend)
    rt = _make_runtime()
    tools = _by_name(build_computer_tools(_secret_config(), accepts_images=True, groups=None))
    await tools["computer_session_start"].coroutine(runtime=rt)
    snap = _observe_json(await tools["computer_observe"].coroutine(runtime=rt, tool_call_id="tc1", window_id=5))["snapshot_id"]

    manager = get_computer_session_manager()
    view = manager.injection_view(session_key_from_context(rt), {snap: "tc1"})
    assert view is not None
    (stored,) = view.texts
    assert stored.text == '[0] textbox "Password" value="[redacted secret]"\n[1] text "[redacted secret] notes"'
