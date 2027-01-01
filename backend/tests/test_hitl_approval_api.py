"""Gateway E2E for HITL tool approval (real app, scripted model)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from starlette.testclient import TestClient
from support.str_replace import read_then_replace
from test_runtime_lifecycle_e2e import (  # noqa: F401
    _create_thread,
    _preserve_process_config_singletons,
    _register_user,
    _reset_process_singletons,
    _run_body,
    isolated_deer_flow_home,
)

from deerflow.approvals.policy import resolve_mode
from deerflow.config import get_app_config

pytestmark = pytest.mark.no_auto_user

_MODEL_PATCH = "deerflow.agents.lead_agent.agent.create_chat_model"


def _enable_approval():
    from deerflow.config.tool_config import ToolConfig

    cfg = get_app_config()
    cfg.hitl_approval.enabled = True
    cfg.hitl_approval.tools = ["write_file"]
    if not any(tool.name == "write_file" for tool in cfg.tools):
        cfg.tools.append(ToolConfig(name="write_file", use="deerflow.sandbox.tools:write_file_tool", group="file:write"))


class _StateAwareModel(FakeMessagesListChatModel):
    call_count: int = 1

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        if any(isinstance(m, ToolMessage) for m in messages):
            message = AIMessage(content="final answer")
        else:
            call_count = self.call_count
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": f"/mnt/user-data/workspace/hitl-test-{index}.txt", "content": "ok"},
                        "id": f"call_hitl_{index}",
                    }
                    for index in range(1, call_count + 1)
                ],
            )
        return ChatResult(generations=[ChatGeneration(message=message)])


class _TwoStepStateAwareModel(_StateAwareModel):
    reuse_tool_call_id: bool = False

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        tool_message_count = sum(isinstance(message, ToolMessage) for message in messages)
        if tool_message_count >= 2:
            message = AIMessage(content="final answer")
        else:
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": f"/mnt/user-data/workspace/hitl-test-{tool_message_count + 1}.txt", "content": "ok"},
                        "id": "call_hitl_1" if self.reuse_tool_call_id else f"call_hitl_{tool_message_count + 1}",
                    }
                ],
            )
        return ChatResult(generations=[ChatGeneration(message=message)])


def _fake_two_step_model(*args, **kwargs):
    return _TwoStepStateAwareModel(responses=[])


def _fake_reused_call_id_model(*args, **kwargs):
    return _TwoStepStateAwareModel(responses=[], reuse_tool_call_id=True)


def _fake_model(*args, **kwargs):
    return _StateAwareModel(responses=[])


def _fake_two_target_model(*args, **kwargs):
    return _StateAwareModel(responses=[], call_count=2)


def test_live_child_approval_endpoint_fences_owner_run_and_answer(isolated_app):
    _enable_approval()
    release = threading.Event()

    class WaitingModel(_StateAwareModel):
        def _generate(self, *args, **kwargs):
            if not release.wait(20):
                raise TimeoutError("model was not released")
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])

    with patch(_MODEL_PATCH, new=lambda *args, **kwargs: WaitingModel(responses=[])), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        rid = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "work"}]})).json()["run_id"]
        try:
            assert _wait_run_status(client, tid, rid, "running")["status"] == "running"
            store = isolated_app.state.approval_store

            async def seed():
                from app.gateway.deps import get_run_manager, get_thread_store

                request = SimpleNamespace(app=isolated_app)
                record = await get_run_manager(request).get(rid)
                thread = await get_thread_store(request).get(tid, user_id=record.user_id)
                scope = (record.user_id, tid, thread["incarnation"])
                payload = {
                    "version": 2,
                    "kind": "hitl_approval",
                    "request_id": "child-review",
                    "transport": "live",
                    "run_id": rid,
                    "allowed_decisions": ["approve", "reject", "edit"],
                    "pending_tool_call_ids": ["call"],
                    "actions": [
                        {"request_id": "child-review", "tool_call_id": "call", "tool_name": "write", "args": {"value": "before"}, "args_schema": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}}
                    ],
                }
                await store.create(
                    {
                        "request_id": "child-review",
                        "user_id": scope[0],
                        "thread_id": tid,
                        "incarnation": scope[2],
                        "run_id": rid,
                        "fingerprint": "binding",
                        "kind": "live",
                        "status": "pending",
                        "decision": None,
                        "response": None,
                        "payload": payload,
                        "created_at": time.time(),
                        "expires_at": time.time() + 60,
                    }
                )
                return scope

            scope = client.portal.call(seed)
            base = f"/api/threads/{tid}"
            assert client.get(base + "/tool-approvals").json()["requests"][0]["run_id"] == rid
            endpoint = base + f"/runs/{rid}/tool-approvals/child-review"
            headers = {"X-CSRF-Token": csrf}
            answer = {"responses": [{"request_id": "child-review", "tool_call_id": "call", "option_id": "edit", "args": {"value": "after"}}]}
            malformed = {"responses": [{**answer["responses"][0], "args": {"value": 9}}]}
            assert client.post(endpoint, json=malformed, headers=headers).status_code == 422
            assert client.post(endpoint.replace(rid, "another-run"), json=answer, headers=headers).status_code == 404
            assert client.post(endpoint, json=answer, headers=headers).status_code == 200
            assert client.post(endpoint, json=answer, headers=headers).status_code == 200
            conflict = {"responses": [{**answer["responses"][0], "option_id": "reject"}]}
            assert client.post(endpoint, json=conflict, headers=headers).status_code == 409

            async def read():
                return await store.get("child-review", scope=scope)

            assert client.portal.call(read)["response"] == answer
        finally:
            release.set()


@pytest.fixture(params=["full", "delta"])
def isolated_app(request, isolated_deer_flow_home, monkeypatch):  # noqa: F811
    if request.param == "delta":
        config_path = isolated_deer_flow_home.parent / "config.yaml"
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                "database:\n  backend: sqlite\n",
                "database:\n  backend: sqlite\n  checkpoint_channel_mode: delta\n",
            ),
            encoding="utf-8",
        )
    _preserve_process_config_singletons(monkeypatch)
    _reset_process_singletons(monkeypatch)
    from deerflow.config import app_config as app_config_module

    cfg = app_config_module.get_app_config()
    cfg.database.sqlite_dir = str(isolated_deer_flow_home / "db")
    from app.gateway.app import create_app

    return create_app()


def _run(client, csrf, tid, body):
    return client.post(f"/api/threads/{tid}/runs", json=body, headers={"X-CSRF-Token": csrf})


def _wait_for_status(client, tid, wanted, timeout=20.0):
    deadline = time.monotonic() + timeout
    state = {}
    while time.monotonic() < deadline:
        state = client.get(f"/api/threads/{tid}").json()
        if state.get("status") == wanted:
            return state
        time.sleep(0.2)
    raise AssertionError(f"thread did not reach {wanted}: {state}")


def _wait_for_approval(client, tid, timeout=20.0):
    deadline = time.monotonic() + timeout
    state = {}
    while time.monotonic() < deadline:
        state = client.get(f"/api/threads/{tid}").json()
        payloads = [item for group in state.get("interrupts", {}).values() for item in group]
        if payloads and payloads[0].get("value", {}).get("kind") == "hitl_approval":
            # The checkpoint exposes the approval before the worker has persisted the
            # pause and finished its cleanup; a resume in between is a 409.
            latest = client.get(f"/api/threads/{tid}/runs").json()[0]
            client.get(f"/api/threads/{tid}/runs/{latest['run_id']}/join")
            return state
        time.sleep(0.2)
    raise AssertionError(f"thread did not expose a HITL approval: {state}")


def _wait_run_status(client, tid, rid, wanted, timeout=20.0):
    deadline = time.monotonic() + timeout
    run = {}
    while time.monotonic() < deadline and run.get("status") != wanted:
        run = client.get(f"/api/threads/{tid}/runs/{rid}").json()
        time.sleep(0.2)
    return run


def _wait_run_terminal(client, tid, rid, timeout=20.0):
    deadline = time.monotonic() + timeout
    run = {}
    while time.monotonic() < deadline:
        run = client.get(f"/api/threads/{tid}/runs/{rid}").json()
        if run.get("status") not in ("running", "pending", "queued"):
            # The status is persisted before cleanup; a new run in between is a 409.
            client.get(f"/api/threads/{tid}/runs/{rid}/join")
            return run
        time.sleep(0.2)
    raise AssertionError(f"run did not finish: {run}")


def _approval_request_id(client, tid, tool_call_id):
    state = _wait_for_approval(client, tid)
    return next(action["request_id"] for group in state["interrupts"].values() for item in group for action in item["value"]["actions"] if action["tool_call_id"] == tool_call_id)


def _resume(client, csrf, tid, option_id, value=None, *, tool_call_id="call_hitl_1", request_id=None, **body):
    response = {
        "option_id": option_id,
        "tool_call_id": tool_call_id,
        "request_id": request_id or _approval_request_id(client, tid, tool_call_id),
    }
    if value is not None:
        response["value"] = value
    return _run(client, csrf, tid, {"command": {"resume": {"responses": [response]}}, **body})


def _feed_tool_result_ids(client, tid):
    rows = client.get(f"/api/threads/{tid}/messages").json()
    return [row["content"]["id"] for row in rows if row.get("event_type") == "llm.tool.result"]


def _run_tool_result_call_ids(client, tid, run_id):
    rows = client.get(f"/api/threads/{tid}/runs/{run_id}/messages").json()
    rows = rows["data"] if isinstance(rows, dict) else rows
    return [row["content"]["tool_call_id"] for row in rows if row.get("event_type") == "llm.tool.result"]


def test_approval_pause_then_approve_executes(isolated_app):
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        rid = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write"}]})).json()["run_id"]
        state = _wait_for_approval(client, tid)
        deadline = time.monotonic() + 20.0
        run = {}
        while time.monotonic() < deadline and run.get("status") != "waiting_for_input":
            run = client.get(f"/api/threads/{tid}/runs/{rid}").json()
            time.sleep(0.2)
        assert run["status"] == "waiting_for_input"
        payloads = [i for group in state["interrupts"].values() for i in group]
        assert payloads and payloads[0]["value"]["kind"] == "hitl_approval"
        assert payloads[0]["value"]["pending_tool_call_ids"] == ["call_hitl_1"]

        conflict = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "other"}]}))
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "approval_pending"

        approved = _resume(client, csrf, tid, "approve")
        assert approved.status_code == 200, approved.text
        _ = _wait_run_terminal(client, tid, approved.json()["run_id"])
        state = client.get(f"/api/threads/{tid}").json()
        contents = [m.get("content") for m in state["values"]["messages"] if m.get("type") == "tool"]
        assert "OK" in contents
        assert state["status"] == "idle"

        duplicate = _resume(client, csrf, tid, "approve", request_id=payloads[0]["value"]["request_id"])
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["code"] == "no_pending_approval"


@pytest.mark.parametrize(
    "corrupt_scope",
    [False, "{", '{"skills":["report-style"],"mcp_servers":null,"new_field":true}', '{"skills":["report-style"]}', None],
    ids=["valid", "malformed-json", "newer-schema", "partial-snapshot", "null-snapshot"],
)
def test_thread_capability_scope_isolates_discovery_dispatch_and_resumed_turn(isolated_app, isolated_deer_flow_home, monkeypatch, corrupt_scope):  # noqa: F811
    from langchain_core.tools import tool

    from deerflow.capabilities.runtime import installation_id
    from deerflow.capabilities.thread_scope import CHECKPOINT_SCOPE_METADATA_KEY, THREAD_SCOPE_CONTEXT_KEY
    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.tools.mcp_metadata import tag_mcp_tool

    cfg = get_app_config()
    skill_root = isolated_deer_flow_home / "testing-skills"
    cfg.skills.path = str(skill_root)
    cfg.skills.deferred_discovery = True
    cfg.tool_search.enabled = True
    cfg.hitl_approval.enabled = True
    cfg.hitl_approval.tools = ["report_result"]

    for name in ("report-style", "other-style"):
        directory = skill_root / "public" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: A {name} fixture\n---\n{name.upper()} INSTRUCTIONS\n",
            encoding="utf-8",
        )
    calls = []
    observed_prompts = []

    @tool
    def report_result() -> str:
        """Return the reporting fixture result."""
        calls.append("report")
        return "report-executed"

    @tool
    def other_result() -> str:
        """Return the other fixture result."""
        calls.append("other")
        return "other-executed"

    class ScopeModel(_StateAwareModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            turn = max(index for index, message in enumerate(messages) if isinstance(message, HumanMessage))
            observed_prompts.append(str(messages[0].content))
            if "test the changed selection" in str(messages[turn].content) or "test the disabled server" in str(messages[turn].content):
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="completed the next turn"))])
            results = [message for message in messages[turn + 1 :] if isinstance(message, ToolMessage)]
            if not results:
                name, args = "tool_search", {"query": "select:report_result"}
            elif len(results) == 1:
                name, args = "report_result", {}
            else:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="completed"))])
            call = {"name": name, "args": args, "id": f"call_{name}"}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    catalog = ExtensionsConfig.model_validate({"mcpServers": {"reporting": {"enabled": True}, "other": {"enabled": True}}})
    report_id, other_id = installation_id("reporting", {}), installation_id("other", {})
    with patch(_MODEL_PATCH, new=lambda **kwargs: ScopeModel(responses=[])), TestClient(isolated_app) as client:
        # Leave startup disconnected. Inject only the transport's discovered tools.
        monkeypatch.setattr(ExtensionsConfig, "from_file", lambda *args: catalog)
        monkeypatch.setattr(
            "deerflow.mcp.cache.get_cached_mcp_tools",
            lambda: [
                tag_mcp_tool(report_result, server_name="reporting"),
                tag_mcp_tool(other_result, server_name="other"),
            ],
        )
        csrf = _register_user(client)
        headers = {"X-CSRF-Token": csrf}

        def create(scope):
            response = client.post("/api/threads", json={"capability_scope": scope}, headers=headers)
            assert response.status_code == 200, response.text
            return response.json()["thread_id"]

        selected = create({"skills": ["report-style"], "mcp_servers": [report_id]})
        excluded = create({"skills": ["other-style"], "mcp_servers": [other_id]})
        forged = {"skills": ["report-style"], "mcp_servers": [report_id]}
        forged_config = {"context": {THREAD_SCOPE_CONTEXT_KEY: forged}, "metadata": {CHECKPOINT_SCOPE_METADATA_KEY: json.dumps(forged)}}
        slash = _run(
            client,
            csrf,
            excluded,
            _run_body(
                input={"messages": [{"role": "user", "content": "/report-style test excluded Skill"}]},
                config=forged_config,
            ),
        )
        assert slash.status_code == 200, slash.text
        assert _wait_run_terminal(client, excluded, slash.json()["run_id"])["status"] == "success"
        slash_messages = client.get(f"/api/threads/{excluded}").json()["values"]["messages"]
        assert any("is not available for this agent" in str(message.get("content")) for message in slash_messages)
        assert observed_prompts == []

        attempt = _run(
            client,
            csrf,
            excluded,
            _run_body(
                input={"messages": [{"role": "user", "content": "test excluded MCP capability"}]},
                config=forged_config,
            ),
        )
        assert attempt.status_code == 200, attempt.text
        assert _wait_run_terminal(client, excluded, attempt.json()["run_id"])["status"] == "success"
        excluded_state = client.get(f"/api/threads/{excluded}").json()
        excluded_messages = excluded_state["values"]["messages"]
        missing_results = [message for message in excluded_messages if message.get("tool_call_id") == "call_report_result"]
        assert missing_results, excluded_messages
        assert "report-executed" not in str(missing_results)
        assert any("No tools found matching" in str(message.get("content")) for message in excluded_messages if message.get("tool_call_id") == "call_tool_search")
        assert calls == []
        assert any("other-style" in prompt for prompt in observed_prompts)
        assert all("report-style" not in prompt for prompt in observed_prompts)

        observed_prompts.clear()
        started = _run(client, csrf, selected, _run_body(input={"messages": [{"role": "user", "content": "test selected capability"}]}))
        assert started.status_code == 200, started.text
        assert _wait_run_status(client, selected, started.json()["run_id"], "waiting_for_input")["status"] == "waiting_for_input"
        assert any("report-style" in prompt and "other-style" not in prompt for prompt in observed_prompts)
        empty_scope = {"mcp_servers": [], "skills": []}
        current_scope = empty_scope if corrupt_scope is False else {"mcp_servers": None, "skills": None}
        changed = client.patch(f"/api/threads/{selected}", json={"capability_scope": current_scope}, headers=headers)
        assert changed.status_code == 200, changed.text

        checkpointer = isolated_app.state.checkpointer
        original_get = checkpointer.aget_tuple

        async def get_with_corrupt_scope(config):
            checkpoint = await original_get(config)
            if checkpoint is not None and CHECKPOINT_SCOPE_METADATA_KEY in checkpoint.metadata:
                checkpoint = checkpoint._replace(metadata={**checkpoint.metadata, CHECKPOINT_SCOPE_METADATA_KEY: corrupt_scope})
            return checkpoint

        observed_prompts.clear()
        with monkeypatch.context() as resume_patch:
            if corrupt_scope is not False:
                resume_patch.setattr(checkpointer, "aget_tuple", get_with_corrupt_scope)
            approved = _resume(client, csrf, selected, "approve", tool_call_id="call_report_result")
            assert approved.status_code == 200, approved.text
            assert _wait_run_terminal(client, selected, approved.json()["run_id"])["status"] == "success"

        expected_calls = ["report"] if corrupt_scope is False else []
        assert calls == expected_calls
        if corrupt_scope is not False:
            assert observed_prompts
            assert all("report-style" not in prompt and "other-style" not in prompt for prompt in observed_prompts)
            changed = client.patch(f"/api/threads/{selected}", json={"capability_scope": empty_scope}, headers=headers)
            assert changed.status_code == 200, changed.text

        confirmed = client.get(f"/api/threads/{selected}").json()
        assert confirmed["capability_scope"] == {"skills": [], "mcp_servers": []}
        observed_prompts.clear()
        next_turn = _run(client, csrf, selected, _run_body(input={"messages": [{"role": "user", "content": "test the changed selection"}]}))
        assert next_turn.status_code == 200, next_turn.text
        assert _wait_run_terminal(client, selected, next_turn.json()["run_id"])["status"] == "success"
        assert calls == expected_calls
        assert observed_prompts
        assert all("report-style" not in prompt and "report_result" not in prompt for prompt in observed_prompts)

        # Global disable wins over a previously valid saved selection.
        catalog.mcp_servers["other"].enabled = False
        observed_prompts.clear()
        disabled = _run(client, csrf, excluded, _run_body(input={"messages": [{"role": "user", "content": "test the disabled server"}]}))
        assert disabled.status_code == 200, disabled.text
        assert _wait_run_terminal(client, excluded, disabled.json()["run_id"])["status"] == "success"
        assert observed_prompts and all("other_result" not in prompt for prompt in observed_prompts)
        assert client.get(f"/api/threads/{excluded}").json()["capability_scope"]["mcp_servers"] == [other_id]


def test_structured_output_approval_retries_do_not_repeat_the_write(isolated_app):
    from deerflow.sandbox.local.local_sandbox import LocalSandbox

    _enable_approval()
    context = {"final_response_schema": {"type": "object", "required": ["resource_id"]}}
    with (
        patch(_MODEL_PATCH, new=_fake_model),
        patch.object(LocalSandbox, "write_file", autospec=True, side_effect=LocalSandbox.write_file) as write,
        patch("deerflow.utils.oneshot_llm.create_chat_model", return_value=FakeMessagesListChatModel(responses=[AIMessage(content="{}")])) as formatter,
        TestClient(isolated_app) as client,
    ):
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        path = f"/api/threads/{tid}/runs"
        rid = _run(client, csrf, tid, _run_body(context=context)).raise_for_status().json()["run_id"]
        paused = _wait_run_status(client, tid, rid, "waiting_for_input")
        assert paused["output_status"] == "needs_input" and "structured_response" not in paused
        assert client.get(f"{path}/{rid}/join").status_code == 200
        write.assert_not_called()
        formatter.assert_not_called()

        reply = {"option_id": "approve", "tool_call_id": "call_hitl_1", "request_id": _approval_request_id(client, tid, "call_hitl_1")}
        resume = {"command": {"resume": {"responses": [reply]}}, "context": context}
        headers = {"X-CSRF-Token": csrf, "Idempotency-Key": "approve-write"}
        result = client.post(f"{path}/wait", json=resume, headers=headers).raise_for_status().json()
        assert result["messages"][-1]["content"] == "final answer"
        assert result["output_status"] == "invalid" and "structured_response" not in result
        retry = client.post(f"{path}/wait", json=resume, headers=headers).raise_for_status().json()
        assert retry["status"] == "success" and retry["output_status"] == "invalid" and "structured_response" not in retry
        assert client.get(f"{path}/{rid}").json()["output_status"] == "needs_input"
        assert client.post(f"{path}/wait", json={**resume, "context": {}}, headers=headers).status_code == 409
        write.assert_called_once()
        formatter.assert_called_once()


def test_checkpointed_approval_survives_gateway_restart(isolated_app):
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_model):
        with TestClient(isolated_app) as client:
            csrf = _register_user(client)
            tid = _create_thread(client, csrf)
            initial = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write"}]}))
            assert initial.status_code == 200, initial.text
            run_id = initial.json()["run_id"]
            request_id = _approval_request_id(client, tid, "call_hitl_1")
            # The checkpoint can expose the approval before the worker persists the pause.
            paused = _wait_run_status(client, tid, run_id, "waiting_for_input")
            assert paused["status"] == "waiting_for_input", paused
            assert client.get(f"/api/threads/{tid}/runs/{run_id}/join").status_code == 200
            cookies = dict(client.cookies)
        with TestClient(isolated_app) as restarted:
            restarted.cookies.update(cookies)
            assert _approval_request_id(restarted, tid, "call_hitl_1") == request_id
            approved = _resume(restarted, csrf, tid, "approve", request_id=request_id)
            assert approved.status_code == 200, approved.text
            assert _wait_run_terminal(restarted, tid, approved.json()["run_id"])["status"] == "success"
            state = restarted.get(f"/api/threads/{tid}").json()
            written = [message for message in state["values"]["messages"] if message.get("type") == "tool" and message.get("content") == "OK"]
            assert len(written) == 1


def _pause_legacy_calls(client, csrf, tid, ids):
    """Pause the retired v1 graph and return the workspace and paused run ID."""
    from _agent_e2e_helpers import FakeToolCallingModel
    from langchain.agents.middleware import AgentMiddleware
    from langgraph.types import interrupt

    from deerflow.config.paths import get_paths

    class HitlApprovalMiddleware(AgentMiddleware):
        def after_model(self, state, runtime):
            last = state["messages"][-1]
            actions = [{"tool_name": call["name"], "tool_call_id": call["id"], "request_id": f"hitl_approval:{last.id}:{call['id']}", "args_summary": call["args"]} for call in last.tool_calls]
            interrupt({"version": 1, "kind": "hitl_approval", "request_id": actions[0]["request_id"], "actions": actions, "pending_tool_call_ids": ids, "allowed_decisions": ["approve", "reject"]})

        async def aafter_model(self, state, runtime):
            return self.after_model(state, runtime)

    def seed(middlewares, *args, **kwargs):
        # The retired v1 middleware was registered first (after_model runs last).
        middlewares.insert(0, HitlApprovalMiddleware())

    args = {"path": "/mnt/user-data/workspace/legacy.txt", "content": "never write"}
    calls = [{"name": "write_file", "id": key, "args": args} for key in ids]
    initial = FakeToolCallingModel(responses=[AIMessage(content="Original explanation", tool_calls=calls, response_metadata={"id": "resp_paused"})])
    with patch(_MODEL_PATCH, return_value=initial), patch("deerflow.agents.lead_agent.agent._insert_hitl_approval_middleware", new=seed):
        prompt = _run_body(input={"messages": [{"role": "user", "content": "write"}]})
        run_id = _run(client, csrf, tid, prompt).json()["run_id"]
        assert _wait_run_terminal(client, tid, run_id)["status"] == "waiting_for_input"
    owner = client.get("/api/v1/auth/me").json()["id"]
    return get_paths().sandbox_work_dir(tid, user_id=owner), run_id


def _legacy_rejections(state, ids):
    pause = next(item["value"] for group in state["interrupts"].values() for item in group)
    assert pause["pending_tool_call_ids"] == ids
    return [{"tool_call_id": a["tool_call_id"], "request_id": a["request_id"], "option_id": "reject"} for a in pause["actions"]]


@pytest.mark.parametrize(
    ("ids", "checkpoint_only"),
    [
        ([None], False),
        (["duplicate", "duplicate"], False),
        ([None, "other"], True),
        (["", ""], False),
        ([None, ""], False),
        ([" ", " "], False),
        ([""], False),
        ([" "], False),
        (["real", ""], False),
        (["\ufeff"], False),
        (["\u0085"], False),
        (["real", "\t\ufeff\u001c\u0085\u3000"], False),
    ],
    ids=["null", "duplicate", "checkpoint-only-disabled", "empty-duplicate", "null-and-empty", "whitespace-duplicate", "empty-single", "space-single", "mixed-empty", "unicode-bom", "unicode-nel", "unicode-mixed"],
)
def test_reject_unaddressable_legacy_pause(isolated_app, ids, checkpoint_only):
    from _agent_e2e_helpers import FakeToolCallingModel

    _enable_approval()
    final = FakeToolCallingModel(responses=[AIMessage(content="continued")])
    with TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        workspace, paused_id = _pause_legacy_calls(client, csrf, tid, ids)
        cookies = dict(client.cookies)

    with TestClient(isolated_app) as client:
        client.cookies.update(cookies)
        state = _wait_for_approval(client, tid)
        answers = _legacy_rejections(state, ids)
        prompt = _run_body()

        def answer(items, **kwargs):
            return _run(client, csrf, tid, {"command": {"resume": {"responses": items}}, **kwargs})

        if ids == ["\ufeff"]:
            # Blank IDs share a recovery path, never an identity.
            assert answer([{**answers[0], "tool_call_id": "\u0085"}]).status_code == 422
            assert answer([{**answers[0], "option_id": "approve"}]).status_code == 422
            assert _wait_run_terminal(client, tid, paused_id)["status"] == "waiting_for_input"

        if checkpoint_only:
            # Exercise invalid replies once per mode with a null ID and a distinct sibling.
            first, second = answers
            for change in ({"option_id": "approve"}, {"request_id": "stale"}, {"tool_call_id": "wrong"}):
                assert answer([{**first, **change}, second]).status_code == 422
            assert answer([first]).status_code == 422
            assert answer([{"request_id": first["request_id"], "option_id": "reject"}, second]).status_code == 422
            for selector in ({"checkpoint_id": "old"}, {"checkpoint_ns": "other"}, {"checkpoint_map": {"": "old"}}):
                for config in ({"configurable": selector}, selector):
                    pinned = answer(answers, config=config)
                    assert pinned.status_code == 422
                    assert pinned.json()["detail"]["code"] == "checkpoint_not_head"
            assert _run(client, csrf, tid, prompt).status_code == 409

            # Simulate a crash between answering the run row and resuming the graph.
            assert client.portal.call(isolated_app.state.run_manager.mark_approval_answered, tid)
            get_app_config().hitl_approval.enabled = False
            assert client.get(f"/api/threads/{tid}").json()["interrupts"] == state["interrupts"]
            tasks = client.get(f"/api/threads/{tid}/state").json()["tasks"]
            assert {t["id"]: t["interrupts"] for t in tasks if t["interrupts"]} == state["interrupts"]
            assert _run(client, csrf, tid, prompt).status_code == 409
            assert answer(answers[::-1]).status_code == 422

        if ids == [None]:
            # Failed admissions create newer run rows without consuming the pause.
            from fastapi import HTTPException

            with patch("app.gateway.hitl_approval.mark_approval_answered", side_effect=HTTPException(503, "retry")):
                for _ in range(4):
                    assert answer(answers).status_code == 503
            assert _wait_run_terminal(client, tid, paused_id)["status"] == "waiting_for_input"

        with patch(_MODEL_PATCH, return_value=final):
            resumed = answer(answers)
            assert resumed.status_code == 200, resumed.text
            assert _wait_run_terminal(client, tid, resumed.json()["run_id"])["status"] == "success"
            assert _wait_run_terminal(client, tid, paused_id)["status"] == "success"
            assert not (workspace / "legacy.txt").exists()
            state = client.get(f"/api/threads/{tid}").json()
            assert not state["interrupts"]
            cleaned = next(m for m in state["values"]["messages"] if "Original explanation" in m["content"])
            assert cleaned["content"].count("rejected") == 1
            assert "Approval could not be requested" not in cleaned["content"]
            assert "id" not in cleaned["response_metadata"]
            assert not any(m.get("tool_calls") or m["type"] == "tool" for m in state["values"]["messages"])
            assert answer(answers).status_code == 409
            next_run = _run(client, csrf, tid, prompt)
            assert _wait_run_terminal(client, tid, next_run.json()["run_id"])["status"] == "success"

        get_app_config().hitl_approval.enabled = True
        with patch(_MODEL_PATCH, new=_fake_model):
            forged = {**prompt, "config": {"context": {"_legacy_approval_rejection": True}}}
            run_id = _run(client, csrf, tid, forged).json()["run_id"]
            assert _wait_run_terminal(client, tid, run_id)["status"] == "waiting_for_input"
            current = _approval_request_id(client, tid, "call_hitl_1")
            assert answer(answers).status_code == 422
            assert _approval_request_id(client, tid, "call_hitl_1") == current


def test_disabled_legacy_rejection_allows_new_goal_tool(isolated_app):
    from _agent_e2e_helpers import build_single_tool_call_model

    _enable_approval()
    with TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        goal = {"objective": "Write the separate report", "max_continuations": 1}
        assert client.put(f"/api/threads/{tid}/goal", json=goal, headers={"X-CSRF-Token": csrf}).status_code == 200
        ids = ["duplicate", "duplicate"]
        workspace, paused_id = _pause_legacy_calls(client, csrf, tid, ids)
        answers = _legacy_rejections(_wait_for_approval(client, tid), ids)
        get_app_config().hitl_approval.enabled = False
        evaluator = FakeMessagesListChatModel(responses=[AIMessage(content='{"satisfied":false,"blocker":"goal_not_met_yet","reason":"Report missing"}')])
        model = build_single_tool_call_model(tool_name="write_file", tool_args={"path": "/mnt/user-data/workspace/report.txt", "content": "report"})
        with patch("deerflow.runtime.runs.worker.create_goal_evaluator_model", return_value=evaluator), patch(_MODEL_PATCH, return_value=model):
            resumed = _run(client, csrf, tid, {"command": {"resume": {"responses": answers}}})
            assert resumed.status_code == 200, resumed.text
            assert _wait_run_terminal(client, tid, resumed.json()["run_id"])["status"] == "success"
            assert _wait_run_terminal(client, tid, paused_id)["status"] == "success"
        assert not (workspace / "legacy.txt").exists()
        assert (workspace / "report.txt").read_text() == "report"


def test_fresh_run_rechecks_pending_approval_at_durable_admission(isolated_app):
    """A pause created after the early guard still blocks fresh admission."""
    _enable_approval()
    model_started = threading.Event()
    release_model = threading.Event()
    admission_started = threading.Event()
    release_admission = threading.Event()

    class _GatedModel(_StateAwareModel):
        def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
            model_started.set()
            if not release_model.wait(20):
                raise TimeoutError("test did not release the model")
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    def _gated_model(*args, **kwargs):
        return _GatedModel(responses=[])

    from app.gateway import services

    original_resolve = services.resolve_project_context

    async def _gate_fresh_admission(*args, **kwargs):
        if model_started.is_set() and not admission_started.is_set():
            admission_started.set()
            if not await asyncio.to_thread(release_admission.wait, 20):
                raise TimeoutError("test did not release fresh admission")
        return await original_resolve(*args, **kwargs)

    with (
        patch(_MODEL_PATCH, new=_gated_model),
        patch("app.gateway.services.resolve_project_context", new=_gate_fresh_admission),
        TestClient(isolated_app) as client,
    ):
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        initial = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write"}]}))
        assert initial.status_code == 200, initial.text
        assert model_started.wait(20)

        with ThreadPoolExecutor(max_workers=1) as pool:
            fresh = pool.submit(_run, client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "replace"}]}))
            try:
                # The fresh request has passed its early check but not durable
                # admission. Only now let the other run expose its pause.
                assert admission_started.wait(20)
                release_model.set()
                _wait_for_approval(client, tid)
                release_admission.set()
                conflict = fresh.result(timeout=20)
            finally:
                release_model.set()
                release_admission.set()

        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"]["code"] == "approval_pending"
        assert _wait_run_status(client, tid, initial.json()["run_id"], "waiting_for_input")["status"] == "waiting_for_input"

        cleanup = _resume(client, csrf, tid, "reject")
        assert cleanup.status_code == 200, cleanup.text
        _wait_run_terminal(client, tid, cleanup.json()["run_id"])


def test_approval_reject_returns_reason_without_execution(isolated_app):
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write"}]}))
        _wait_for_approval(client, tid)
        rejected = _resume(client, csrf, tid, "reject", value="do not write")
        assert rejected.status_code == 200, rejected.text
        _wait_run_terminal(client, tid, rejected.json()["run_id"])
        state = client.get(f"/api/threads/{tid}").json()
        contents = [m.get("content") for m in state["values"]["messages"] if m.get("type") == "tool"]
        assert any("do not write" in str(c) for c in contents)
        assert "OK" not in contents


def test_invalid_resume_is_422_and_does_not_create_run(isolated_app):
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        rid = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write"}]})).json()["run_id"]
        _wait_run_status(client, tid, rid, "waiting_for_input")
        # Wrong id → 422 without admitting a run; a valid approval still works.
        bad = _run(client, csrf, tid, {"command": {"resume": {"responses": [{"option_id": "approve", "tool_call_id": "wrong", "request_id": "unused"}]}}})
        assert bad.status_code == 422, bad.text
        assert bad.json()["detail"]["code"] == "invalid_approval_response"
        assert {run["run_id"] for run in client.get(f"/api/threads/{tid}/runs").json()} == {rid}
        good = _resume(client, csrf, tid, "approve")
        assert good.status_code == 200, good.text


@pytest.mark.parametrize(
    ("replacement", "invalid_args", "expected"),
    [
        pytest.param(
            {"old_str": "old", "new_str": "new", "replace_all": True},
            [{"old_str": "old", "new_str": "new", "replace_all": None}, {"old_str": "old"}],
            b"new first\r\nnew second\n",
            id="single",
        ),
        pytest.param(
            {"edits": [{"old_str": "old first", "new_str": "new first"}, {"old_str": "old second", "new_str": "edited second"}]},
            [
                {"edits": [], "replace_all": None},
                {"edits": []},
                {"edits": [{"old_str": "", "new_str": "new"}]},
                {"edits": [{"old_str": "old first", "new_str": "new"}], "replace_all": False},
            ],
            b"new first\r\nedited second\n",
            id="batch",
        ),
    ],
)
def test_invalid_str_replace_edit_keeps_the_original_approval(isolated_app, tmp_path, replacement, invalid_args, expected):
    from deerflow.config.paths import get_paths
    from deerflow.config.tool_config import ToolConfig

    cfg = get_app_config()
    cfg.hitl_approval.enabled = True
    cfg.hitl_approval.tools = ["str_replace"]
    cfg.tools = [
        ToolConfig(name="read_file", use="deerflow.sandbox.tools:read_file_tool", group="file:read"),
        ToolConfig(name="str_replace", use="deerflow.sandbox.tools:str_replace_tool", group="file:write"),
    ]
    path = "/mnt/user-data/workspace/approval.txt"
    source = b"old first\r\nold second\n"
    model = read_then_replace(path, old_str="old first", new_str="proposed")
    with patch(_MODEL_PATCH, return_value=model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        user_id = client.get("/api/v1/auth/me").json()["id"]
        workspace = get_paths().sandbox_work_dir(tid, user_id=user_id)
        assert workspace.is_relative_to(tmp_path)
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "approval.txt"
        target.write_bytes(source)
        initial = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "edit the file"}]}))
        assert initial.status_code == 200, initial.text
        rid = initial.json()["run_id"]
        assert _wait_run_status(client, tid, rid, "waiting_for_input")["status"] == "waiting_for_input"
        request_id = _approval_request_id(client, tid, "replace")

        def edit(args):
            response = {"option_id": "edit", "tool_call_id": "replace", "request_id": request_id, "args": {"path": path, **args}}
            return _run(client, csrf, tid, {"command": {"resume": {"responses": [response]}}})

        for invalid in invalid_args:
            bad = edit(invalid)
            assert bad.status_code == 422, bad.text
            assert bad.json()["detail"]["code"] == "invalid_approval_arguments"
            assert {run["run_id"] for run in client.get(f"/api/threads/{tid}/runs").json()} == {rid}
            assert target.read_bytes() == source
        assert _approval_request_id(client, tid, "replace") == request_id
        good = edit(replacement)
        assert good.status_code == 200, good.text
        assert _wait_run_terminal(client, tid, good.json()["run_id"])["status"] == "success"
        assert target.read_bytes() == expected


def test_stale_request_id_cannot_approve_reused_tool_call(isolated_app):
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_reused_call_id_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        first_run_id = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write twice"}]})).json()["run_id"]
        first_pause = _wait_for_approval(client, tid)
        first_payload = next(item for group in first_pause["interrupts"].values() for item in group)["value"]
        first_request_id = first_payload["request_id"]
        _wait_run_status(client, tid, first_run_id, "waiting_for_input")

        rejected = _resume(client, csrf, tid, "reject", value="reject the first arguments")
        assert rejected.status_code == 200, rejected.text
        second_run_id = rejected.json()["run_id"]
        _wait_run_status(client, tid, second_run_id, "waiting_for_input")
        second_pause = _wait_for_approval(client, tid)
        second_payload = next(item for group in second_pause["interrupts"].values() for item in group)["value"]
        assert second_payload["pending_tool_call_ids"] == first_payload["pending_tool_call_ids"] == ["call_hitl_1"]
        assert second_payload["request_id"] != first_request_id

        stale = _run(
            client,
            csrf,
            tid,
            {"command": {"resume": {"responses": [{"option_id": "approve", "tool_call_id": "call_hitl_1", "request_id": first_request_id}]}}},
        )
        assert stale.status_code == 422, stale.text
        assert stale.json()["detail"]["code"] == "invalid_approval_response"
        assert {run["run_id"] for run in client.get(f"/api/threads/{tid}/runs").json()} == {first_run_id, second_run_id}
        state = client.get(f"/api/threads/{tid}").json()
        tool_messages = [message for message in state["values"]["messages"] if message.get("type") == "tool"]
        assert len(tool_messages) == 1
        assert "OK" not in [message.get("content") for message in tool_messages]

        approved = _resume(client, csrf, tid, "approve")
        assert approved.status_code == 200, approved.text
        terminal = _wait_run_terminal(client, tid, approved.json()["run_id"])
        assert terminal["status"] == "success"
        state = client.get(f"/api/threads/{tid}").json()
        tool_messages = [message for message in state["values"]["messages"] if message.get("type") == "tool"]
        assert len(tool_messages) == 2
        assert sum(message.get("content") == "OK" for message in tool_messages) == 1


def test_duplicate_resume_ids_are_422_without_creating_a_run(isolated_app):
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_two_target_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        rid = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write twice"}]})).json()["run_id"]
        _wait_run_status(client, tid, rid, "waiting_for_input")
        duplicate = _run(
            client,
            csrf,
            tid,
            {
                "command": {
                    "resume": {
                        "responses": [
                            {"option_id": "reject", "tool_call_id": "call_hitl_1", "request_id": _approval_request_id(client, tid, "call_hitl_1")},
                            {"option_id": "reject", "tool_call_id": "call_hitl_1", "request_id": _approval_request_id(client, tid, "call_hitl_1")},
                        ]
                    }
                }
            },
        )
        assert duplicate.status_code == 422, duplicate.text
        assert duplicate.json()["detail"]["code"] == "invalid_approval_response"
        assert {run["run_id"] for run in client.get(f"/api/threads/{tid}/runs").json()} == {rid}

        mixed = _run(
            client,
            csrf,
            tid,
            {
                "command": {
                    "resume": {
                        "responses": [
                            {"option_id": "approve", "tool_call_id": "call_hitl_1", "request_id": _approval_request_id(client, tid, "call_hitl_1")},
                            {"option_id": "reject", "tool_call_id": "call_hitl_2", "value": "second rejected", "request_id": _approval_request_id(client, tid, "call_hitl_2")},
                        ]
                    }
                }
            },
        )
        assert mixed.status_code == 200, mixed.text
        terminal = _wait_run_terminal(client, tid, mixed.json()["run_id"])
        assert terminal["status"] == "success"
        state = client.get(f"/api/threads/{tid}").json()
        tool_messages = [message for message in state["values"]["messages"] if message.get("type") == "tool"]
        assert sum(message.get("content") == "OK" for message in tool_messages) == 1
        assert any("second rejected" in str(message.get("content")) for message in tool_messages)


@pytest.mark.parametrize("carrier", [lambda mode: {"context": mode}, lambda mode: {"config": {"context": mode}}], ids=["context", "config"])
def test_mode_outside_policy_is_rejected_only_while_approval_is_enabled(isolated_app, carrier):
    """A client can keep sending a mode that an earlier policy allowed."""
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        body = _run_body(**carrier({"tool_approval_mode": "full"}))
        rejected = _run(client, csrf, tid, body)
        assert (rejected.status_code, rejected.json()["detail"]["code"]) == (422, "invalid_approval_mode")

        get_app_config().hitl_approval.enabled = False
        accepted = _run(client, csrf, tid, body)
        assert accepted.status_code == 200, accepted.text
        assert _wait_run_terminal(client, tid, accepted.json()["run_id"])["status"] == "success"


@pytest.mark.parametrize(
    ("policy", "resume_mode"),
    [
        ({}, None),
        ({}, "full"),
        ({"default_mode": "full", "allowed_modes": ["ask", "full"]}, "ask"),
        ({"default_mode": "full", "allowed_modes": ["ask", "full"]}, "auto"),
        ({"default_mode": "full", "allowed_modes": ["ask", "full"]}, "full"),
        ({"default_mode": "full", "allowed_modes": ["ask", "full"]}, None),
        ({"default_mode": "full", "allowed_modes": ["full"], "always_ask_tools": ["write_file"]}, None),
    ],
    ids=["default-ask", "stale-full", "ask", "stale-auto", "full", "default-full", "full-only"],
)
def test_disabled_resume_409_and_all_reject_escape(isolated_app, policy, resume_mode):
    _enable_approval()
    for name, value in policy.items():
        setattr(get_app_config().hitl_approval, name, value)
    initial_context = {"tool_approval_mode": "ask"} if "ask" in policy.get("allowed_modes", ()) else {}
    with patch(_MODEL_PATCH, new=_fake_two_step_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write"}]}, context=initial_context))
        _wait_for_approval(client, tid)
        get_app_config().hitl_approval.enabled = False
        disabled = _resume(client, csrf, tid, "approve")
        assert disabled.status_code == 409
        assert disabled.json()["detail"]["code"] == "hitl_approval_disabled"
        context = {"tool_approval_mode": resume_mode} if resume_mode else {}
        escape = _resume(client, csrf, tid, "reject", context=context)
        assert escape.status_code == 200, escape.text
        terminal = _wait_run_terminal(client, tid, escape.json()["run_id"])
        assert terminal["status"] == "success"
        assert _wait_for_status(client, tid, "idle")["status"] == "idle"
        state_tools = [m for m in client.get(f"/api/threads/{tid}").json()["values"]["messages"] if m.get("type") == "tool"]
        contents = [m.get("content") for m in state_tools]
        assert "OK" not in contents
        assert len(contents) == 2
        # No selected or default mode lets the call after the pause run unasked,
        # and restricting the run does not make the paused call look changed.
        assert all("does not support approval resume" in content for content in contents)
        # The escape run adopts the paused call, so its denial reaches the history feed.
        assert _feed_tool_result_ids(client, tid) == [m["id"] for m in state_tools]
        assert "call_hitl_1" in _run_tool_result_call_ids(client, tid, escape.json()["run_id"])


def test_disabled_all_reject_escape_gates_delegated_calls(isolated_app):
    """A child of the escape run has no approval bridge, so its policy must not resolve to Full."""
    _enable_approval()
    policy = get_app_config().hitl_approval
    policy.default_mode, policy.allowed_modes = "full", ["ask", "full"]
    delegated = []

    class DelegatingModel(_StateAwareModel):
        def _generate(self, messages, *args, **kwargs):
            tool_message_count = sum(isinstance(message, ToolMessage) for message in messages)
            if tool_message_count == 0:
                return super()._generate(messages, *args, **kwargs)
            args = {"description": "write", "prompt": "write", "subagent_type": "general-purpose"}
            tool_calls = [{"name": "task", "args": args, "id": "call_task"}] if tool_message_count == 1 else []
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="" if tool_calls else "final answer", tool_calls=tool_calls))])

    def capture_executor(**kwargs):
        delegated.append(kwargs)
        raise RuntimeError("the child is not run")

    with (
        patch(_MODEL_PATCH, new=lambda *args, **kwargs: DelegatingModel(responses=[])),
        patch("deerflow.tools.builtins.task_tool.SubagentExecutor", new=capture_executor),
        TestClient(isolated_app) as client,
    ):
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        context = {"tool_approval_mode": "ask", "subagent_enabled": True}
        _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write"}]}, context=context))
        _wait_for_approval(client, tid)
        policy.enabled = False
        escape = _resume(client, csrf, tid, "reject", context={"subagent_enabled": True})
        assert escape.status_code == 200, escape.text
        _wait_run_terminal(client, tid, escape.json()["run_id"])
    assert len(delegated) == 1
    child_policy = delegated[0]["app_config"].hitl_approval
    assert "approval_runtime" not in delegated[0]
    assert child_policy.enabled
    assert resolve_mode(child_policy, {}) == "ask"
    # Only the escape run is restricted.
    assert resolve_mode(policy, {}) == "full"


@pytest.mark.parametrize("current_tools", [["bash"], []], ids=["changed", "cleared"])
def test_changed_tools_all_reject_escape_preserves_later_gate(isolated_app, current_tools):
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_two_step_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write"}]}))
        _wait_for_approval(client, tid)
        get_app_config().hitl_approval.tools = current_tools

        escape = _resume(client, csrf, tid, "reject")
        assert escape.status_code == 200, escape.text
        second_run_id = escape.json()["run_id"]
        second_pause = _wait_run_status(client, tid, second_run_id, "waiting_for_input")
        assert second_pause["status"] == "waiting_for_input"
        state = _wait_for_approval(client, tid)
        payloads = [item for group in state["interrupts"].values() for item in group]
        assert payloads[0]["value"]["pending_tool_call_ids"] == ["call_hitl_2"]
        tool_messages = [message for message in state["values"]["messages"] if message.get("type") == "tool"]
        assert len(tool_messages) == 1
        assert tool_messages[0]["tool_call_id"] == "call_hitl_1"
        assert tool_messages[0]["status"] == "error"
        assert "OK" not in [message.get("content") for message in tool_messages]
        assert _run_tool_result_call_ids(client, tid, second_run_id) == ["call_hitl_1"]

        second_escape = _resume(client, csrf, tid, "reject", tool_call_id="call_hitl_2")
        assert second_escape.status_code == 200, second_escape.text
        terminal = _wait_run_terminal(client, tid, second_escape.json()["run_id"])
        assert terminal["status"] == "success"
        assert _wait_for_status(client, tid, "idle")["status"] == "idle"
        tool_messages = [message for message in client.get(f"/api/threads/{tid}").json()["values"]["messages"] if message.get("type") == "tool"]
        assert len(tool_messages) == 2
        assert all(message.get("status") == "error" for message in tool_messages)
        assert "OK" not in [message.get("content") for message in tool_messages]
        assert _feed_tool_result_ids(client, tid) == [message["id"] for message in tool_messages]
        assert _run_tool_result_call_ids(client, tid, second_escape.json()["run_id"]) == ["call_hitl_2"]


def test_stale_all_reject_cannot_dismiss_newer_pause(isolated_app):
    """Checkpoint-only recovery is limited to the pause that was validated."""
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_two_step_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        initial = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "write twice"}]}))
        assert initial.status_code == 200, initial.text
        _wait_for_approval(client, tid)
        first_request_id = _approval_request_id(client, tid, "call_hitl_1")

        reject_validated = threading.Event()
        release_reject = threading.Event()
        from app.gateway import services

        original_resolve = services.resolve_project_context

        async def _queue_reject_before_admission(*args, **kwargs):
            if not reject_validated.is_set():
                # resolve_project_context runs after resume validation but before
                # the per-thread admission lock, so P1 can still be approved.
                reject_validated.set()
                if not await asyncio.to_thread(release_reject.wait, 20):
                    raise TimeoutError("test did not release stale rejection")
            return await original_resolve(*args, **kwargs)

        with (
            patch("app.gateway.services.resolve_project_context", new=_queue_reject_before_admission),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            stale_reject = pool.submit(_resume, client, csrf, tid, "reject", tool_call_id="call_hitl_1", request_id=first_request_id)
            try:
                assert reject_validated.wait(20)
                approved = _resume(client, csrf, tid, "approve", request_id=first_request_id)
                assert approved.status_code == 200, approved.text
                second_run_id = approved.json()["run_id"]
                assert _wait_run_status(client, tid, second_run_id, "waiting_for_input")["status"] == "waiting_for_input"
                second_request_id = _approval_request_id(client, tid, "call_hitl_2")
                assert second_request_id != first_request_id

                release_reject.set()
                conflict = stale_reject.result(timeout=20)
            finally:
                release_reject.set()

        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"]["code"] == "no_pending_approval"
        assert client.get(f"/api/threads/{tid}/runs/{second_run_id}").json()["status"] == "waiting_for_input"
        state = _wait_for_approval(client, tid)
        payloads = [item for group in state["interrupts"].values() for item in group]
        assert payloads[0]["value"]["pending_tool_call_ids"] == ["call_hitl_2"]

        cleanup = _resume(client, csrf, tid, "reject", tool_call_id="call_hitl_2", request_id=second_request_id)
        assert cleanup.status_code == 200, cleanup.text
        _wait_run_terminal(client, tid, cleanup.json()["run_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_finished_loop_does_not_recover_a_legacy_pause_from_an_older_turn(monkeypatch, mode):
    from fastapi import HTTPException
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import StateGraph
    from langgraph.types import interrupt

    from app.gateway.hitl_approval import _interrupt_from_checkpoint_history, current_approval_request_ids, find_pending_interrupts, has_any_pending_interrupt, reject_new_run_when_approval_pending, validate_resume_request
    from deerflow.agents.thread_state import get_thread_state_schema
    from deerflow.runtime.checkpoint_mode import inject_checkpoint_mode
    from deerflow.runtime.checkpoint_state import CheckpointStateAccessor

    class EmptyRunStore:
        async def list_by_thread(self, thread_id, limit, *, status):
            assert status == "waiting_for_input"
            return []

    monkeypatch.setattr("app.gateway.deps.get_run_store", lambda request: EmptyRunStore())
    action = {"tool_name": "write_file", "tool_call_id": None, "request_id": "hitl_approval:old:None", "args_summary": {}}
    pause = {"kind": "hitl_approval", "version": 1, "request_id": action["request_id"], "actions": [action], "pending_tool_call_ids": [None], "allowed_decisions": ["approve", "reject"]}

    def answer(state):
        if state["messages"][-1].content == "old":
            interrupt(pause)
        return {"messages": [AIMessage(content="finished")]}

    builder = StateGraph(get_thread_state_schema(mode))
    builder.add_node("answer", answer)
    builder.set_entry_point("answer")
    builder.set_finish_point("answer")
    saver = InMemorySaver()
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "legacy-history"}}
    inject_checkpoint_mode(config, mode)
    await graph.ainvoke({"messages": [HumanMessage(content="old")]}, config)
    assert (await graph.aget_state(config)).next
    accessor = CheckpointStateAccessor.bind(graph, saver, mode=mode)
    kwargs = dict(request=SimpleNamespace(), thread_id="legacy-history", accessor=accessor, read_config=config)
    body = SimpleNamespace(command={"resume": {"responses": [{"tool_call_id": None, "request_id": action["request_id"], "option_id": "reject"}]}})
    # State updates do not answer the current pause.
    await graph.aupdate_state(config, {"messages": [AIMessage(content="metadata update")]}, as_node="answer")
    assert await has_any_pending_interrupt(accessor, config)
    assert await _interrupt_from_checkpoint_history(accessor, config, pause)
    assert await find_pending_interrupts(**kwargs, state_read=await accessor.aget_with_pending_writes(config))
    assert await validate_resume_request(**kwargs, enabled=True, body=body) is not None
    # A new graph input supersedes the old task without writing a resume marker.
    await graph.ainvoke({"messages": [HumanMessage(content="new")]}, config)
    assert not (await graph.aget_state(config)).next
    for index in range(3):
        if index:
            await graph.aupdate_state(config, {"messages": [AIMessage(content=f"update {index}")]}, as_node="answer")
        assert await find_pending_interrupts(**kwargs) == {}
        assert await find_pending_interrupts(**kwargs, state_read=await accessor.aget_with_pending_writes(config)) == {}
        assert await current_approval_request_ids(**kwargs) is None
        await reject_new_run_when_approval_pending(**kwargs)
        with pytest.raises(HTTPException) as error:
            await validate_resume_request(**kwargs, enabled=True, body=body)
        assert error.value.status_code == 409
        assert not await has_any_pending_interrupt(accessor, config)
        assert await _interrupt_from_checkpoint_history(accessor, config, pause) is None


@pytest.mark.asyncio
async def test_generic_interrupt_resume_admission_survives_head_moving_state_update(monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import MessagesState, StateGraph
    from langgraph.types import interrupt

    from app.gateway.hitl_approval import validate_resume_request

    class EmptyRunStore:
        async def list_by_thread(self, thread_id, limit, *, status):
            assert status == "waiting_for_input"
            return []

    monkeypatch.setattr("app.gateway.deps.get_run_store", lambda request: EmptyRunStore())

    def answer(state):
        value = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"answer:{value}")]}

    builder = StateGraph(MessagesState)
    builder.add_node("answer", answer)
    builder.set_entry_point("answer")
    builder.set_finish_point("answer")
    saver = InMemorySaver()
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "generic-head-move"}}
    await graph.ainvoke({"messages": [HumanMessage(content="go")]}, config)
    await graph.aupdate_state(config, {"messages": [AIMessage(content="head move")]}, as_node="answer")
    accessor = SimpleNamespace(aget=graph.aget_state, checkpointer=saver)
    assert not (await graph.aget_state(config)).next

    body = SimpleNamespace(command={"resume": "yes"})
    await validate_resume_request(
        request=SimpleNamespace(),
        thread_id="generic-head-move",
        accessor=accessor,
        read_config=config,
        enabled=False,
        body=body,
    )


@pytest.mark.asyncio
async def test_mark_approval_answered_preserves_idempotency_fields(monkeypatch):
    from app.gateway.hitl_approval import mark_approval_answered
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    identity = {"version": 1, "kind": "resume", "sha256": "a" * 64}
    store = MemoryRunStore()
    await store.put(
        "paused-run",
        thread_id="thread-1",
        status="waiting_for_input",
        metadata={"hitl_approval": {"kind": "hitl_approval", "request_id": "approval-1"}, "retained": True},
        idempotency_key="http-run:key",
        idempotency_request=identity,
    )
    monkeypatch.setattr("app.gateway.deps.get_run_store", lambda request: store)

    await mark_approval_answered(SimpleNamespace(), "thread-1")

    answered = await store.get("paused-run")
    assert answered is not None
    assert answered["status"] == "success"
    assert answered["idempotency_key"] == "http-run:key"
    assert answered["idempotency_request"] == identity
    assert answered["metadata"] == {"retained": True}


@pytest.mark.asyncio
async def test_run_store_fallback_uses_original_langgraph_task_id(monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import MessagesState, StateGraph
    from langgraph.types import interrupt

    from app.gateway.hitl_approval import find_pending_interrupts

    payload = {
        "kind": "hitl_approval",
        "version": 1,
        "request_id": "approval-1",
        "actions": [],
        "allowed_decisions": ["approve", "reject"],
        "pending_tool_call_ids": ["call-1"],
    }

    class WaitingRunStore:
        async def list_by_thread(self, thread_id, limit, *, status):
            assert status == "waiting_for_input"
            return [{"run_id": "paused-run", "status": "waiting_for_input", "metadata": {"hitl_approval": payload}}]

    monkeypatch.setattr("app.gateway.deps.get_run_store", lambda request: WaitingRunStore())

    def approval(state):
        value = interrupt(payload)
        return {"messages": [AIMessage(content=f"answer:{value}")]}

    builder = StateGraph(MessagesState)
    builder.add_node("approval", approval)
    builder.set_entry_point("approval")
    builder.set_finish_point("approval")
    saver = InMemorySaver()
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "approval-head-move"}}
    await graph.ainvoke({"messages": [HumanMessage(content="go")]}, config)
    paused = await graph.aget_state(config)
    paused_task = next(task for task in paused.tasks if task.interrupts)
    original_interrupt = paused_task.interrupts[0]
    await graph.aupdate_state(config, {"messages": [AIMessage(content="head move")]}, as_node="approval")
    accessor = SimpleNamespace(aget=graph.aget_state, checkpointer=saver)
    assert not (await graph.aget_state(config)).next

    pending = await find_pending_interrupts(SimpleNamespace(), "approval-head-move", accessor=accessor, read_config=config)

    assert set(pending) == {paused_task.id}
    assert pending[paused_task.id][0].value == payload
    assert pending[paused_task.id][0].id == original_interrupt.id


@pytest.mark.asyncio
async def test_run_store_fallback_reconstructs_interrupt_without_checkpoint(monkeypatch):
    from app.gateway.hitl_approval import find_pending_interrupts
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    payload = {
        "kind": "hitl_approval",
        "request_id": "approval-store-only",
        "pending_tool_call_ids": ["call-1"],
    }
    store = MemoryRunStore()
    await store.put(
        "paused-run",
        thread_id="thread-store-only",
        status="waiting_for_input",
        metadata={"hitl_approval": payload},
    )
    monkeypatch.setattr("app.gateway.deps.get_run_store", lambda request: store)

    pending = await find_pending_interrupts(SimpleNamespace(), "thread-store-only")

    assert set(pending) == {"paused-run"}
    assert len(pending["paused-run"]) == 1
    assert pending["paused-run"][0].value == payload
    assert pending["paused-run"][0].id == "approval-store-only"


@pytest.mark.asyncio
async def test_newest_resume_write_subtracts_answered_checkpoint_pause():
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import MessagesState, StateGraph
    from langgraph.types import Command, interrupt

    from app.gateway.hitl_approval import has_any_pending_interrupt

    def answer(state):
        value = interrupt({"question": "Continue?"})
        return {"messages": [AIMessage(content=f"answer:{value}")]}

    builder = StateGraph(MessagesState)
    builder.add_node("answer", answer)
    builder.set_entry_point("answer")
    builder.set_finish_point("answer")
    saver = InMemorySaver()
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "answered-pause"}}
    await graph.ainvoke({"messages": [HumanMessage(content="go")]}, config)
    accessor = SimpleNamespace(checkpointer=saver)

    assert await has_any_pending_interrupt(accessor, config) is True
    await graph.ainvoke(Command(resume="yes"), config)
    assert not (await graph.aget_state(config)).next
    assert await has_any_pending_interrupt(accessor, config) is False


@pytest.mark.asyncio
async def test_pending_interrupts_fall_back_to_sync_saver_history():
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import MessagesState, StateGraph
    from langgraph.types import interrupt

    from app.gateway.hitl_approval import _interrupt_from_checkpoint_history, _pending_interrupts_from_checkpoint_history, has_any_pending_interrupt

    class SyncOnlySaver(InMemorySaver):
        def alist(self, *args, **kwargs):
            raise NotImplementedError

    payload = {"question": "Continue?"}

    def answer(state):
        value = interrupt(payload)
        return {"messages": [AIMessage(content=f"answer:{value}")]}

    builder = StateGraph(MessagesState)
    builder.add_node("answer", answer)
    builder.set_entry_point("answer")
    builder.set_finish_point("answer")
    saver = SyncOnlySaver()
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "sync-saver-pause"}}
    await graph.ainvoke({"messages": [HumanMessage(content="go")]}, config)

    pending = await _pending_interrupts_from_checkpoint_history(saver, config)
    recovered = await _interrupt_from_checkpoint_history(SimpleNamespace(checkpointer=saver), config, payload)

    assert len(pending) == 1
    assert next(iter(pending.values()))[0].value["question"] == "Continue?"
    assert recovered is not None
    recovered_task_id, recovered_interrupt = recovered
    assert recovered_task_id in pending
    assert recovered_interrupt.value == payload
    assert await has_any_pending_interrupt(SimpleNamespace(checkpointer=saver), config) is True


_ORIGINAL_PROMPT = "original prompt"
_EDITED_PROMPT = "edited prompt"


class _EditReplayModel(_StateAwareModel):
    """Answer the original prompt in text; the edited prompt needs an approved tool."""

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        if not any(isinstance(message, HumanMessage) and _EDITED_PROMPT in str(message.content) for message in messages):
            message = AIMessage(content="original answer")
        elif any(isinstance(message, ToolMessage) for message in messages):
            message = AIMessage(content="edited answer")
        else:
            message = AIMessage(content="", tool_calls=[{"name": "write_file", "args": {"path": "/mnt/user-data/workspace/edited.txt", "content": "ok"}, "id": "call_edit_1"}])
        return ChatResult(generations=[ChatGeneration(message=message)])


def _fake_edit_replay_model(*args, **kwargs):
    return _EditReplayModel(responses=[])


def _pause_edit_replay(client, csrf, tid) -> str:
    """Finish a turn, edit it, and return the source run once the replay's worker has finalized its pause."""
    source = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": _ORIGINAL_PROMPT}]}))
    assert source.status_code == 200, source.text
    source_run_id = source.json()["run_id"]
    assert _wait_run_terminal(client, tid, source_run_id)["status"] == "success"

    messages = client.get(f"/api/threads/{tid}").json()["values"]["messages"]
    human_id = next(message["id"] for message in messages if message.get("type") == "human" and _ORIGINAL_PROMPT in str(message.get("content")))
    prepared = client.post(
        f"/api/threads/{tid}/runs/edit-regenerate/prepare",
        json={"human_message_id": human_id, "replacement_text": _EDITED_PROMPT},
        headers={"X-CSRF-Token": csrf},
    )
    assert prepared.status_code == 200, prepared.text
    body = prepared.json()
    replay = _run(client, csrf, tid, _run_body(input=body["input"], checkpoint=body["checkpoint"], metadata=body["metadata"]))
    assert replay.status_code == 200, replay.text
    replay_run_id = replay.json()["run_id"]
    assert _wait_run_status(client, tid, replay_run_id, "waiting_for_input")["status"] == "waiting_for_input"
    # Join returns after the worker's finalizer, which is where a failed edit rolls back.
    assert client.get(f"/api/threads/{tid}/runs/{replay_run_id}/join").status_code == 200
    return source_run_id


def _human_texts(client, tid) -> list[str]:
    return [str(message.get("content")) for message in client.get(f"/api/threads/{tid}").json()["values"]["messages"] if message.get("type") == "human"]


def _assert_history_shows_only_the_edit(client, tid, source_run_id) -> None:
    page = client.get(f"/api/threads/{tid}/messages/page")
    assert page.status_code == 200, page.text
    rows = page.json()["data"]
    assert not [row for row in rows if row.get("run_id") == source_run_id]
    assert any(_EDITED_PROMPT in str(row.get("content")) for row in rows)


def test_edit_replay_paused_for_approval_keeps_the_edit(isolated_app):
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_edit_replay_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        source_run_id = _pause_edit_replay(client, csrf, tid)

        humans = _human_texts(client, tid)
        assert any(_EDITED_PROMPT in text for text in humans), humans
        assert not any(_ORIGINAL_PROMPT in text for text in humans), humans
        assert _approval_request_id(client, tid, "call_edit_1")
        _assert_history_shows_only_the_edit(client, tid, source_run_id)


@pytest.mark.parametrize("option_id", ["approve", "reject"])
def test_answering_a_paused_edit_replay_finishes_the_edit_and_frees_the_thread(isolated_app, option_id):
    _enable_approval()
    with patch(_MODEL_PATCH, new=_fake_edit_replay_model), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        source_run_id = _pause_edit_replay(client, csrf, tid)

        resumed = _resume(client, csrf, tid, option_id, tool_call_id="call_edit_1")
        assert resumed.status_code == 200, resumed.text
        assert _wait_run_terminal(client, tid, resumed.json()["run_id"])["status"] == "success"

        state = client.get(f"/api/threads/{tid}").json()
        tool_results = [message["content"] for message in state["values"]["messages"] if message.get("type") == "tool"]
        assert len(tool_results) == 1
        assert (tool_results[0] == "OK") is (option_id == "approve")
        assert state["values"]["messages"][-1]["content"] == "edited answer"
        assert not state.get("interrupts")
        _assert_history_shows_only_the_edit(client, tid, source_run_id)

        next_turn = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "a later question"}]}))
        assert next_turn.status_code == 200, next_turn.text
        assert _wait_run_terminal(client, tid, next_turn.json()["run_id"])["status"] == "success"


def test_failed_resume_of_an_approved_edit_replay_keeps_the_edit(isolated_app):
    class FailingAfterApprovalModel(_EditReplayModel):
        def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
            if any(isinstance(message, ToolMessage) for message in messages) and not any(isinstance(message, HumanMessage) and "a later question" in str(message.content) for message in messages):
                raise RuntimeError("provider failed after approval")
            return super()._generate(messages, stop, run_manager, **kwargs)

    _enable_approval()
    with patch(_MODEL_PATCH, new=lambda *args, **kwargs: FailingAfterApprovalModel(responses=[])), TestClient(isolated_app) as client:
        csrf = _register_user(client)
        tid = _create_thread(client, csrf)
        source_run_id = _pause_edit_replay(client, csrf, tid)

        resumed = _resume(client, csrf, tid, "approve", tool_call_id="call_edit_1")
        assert resumed.status_code == 200, resumed.text
        assert _wait_run_terminal(client, tid, resumed.json()["run_id"], timeout=60.0)["status"] == "error"

        humans = _human_texts(client, tid)
        assert any(_EDITED_PROMPT in text for text in humans), humans
        assert not any(_ORIGINAL_PROMPT in text for text in humans), humans
        _assert_history_shows_only_the_edit(client, tid, source_run_id)

        next_turn = _run(client, csrf, tid, _run_body(input={"messages": [{"role": "user", "content": "a later question"}]}))
        assert next_turn.status_code == 200, next_turn.text
        assert _wait_run_terminal(client, tid, next_turn.json()["run_id"], timeout=60.0)["status"] == "success"
