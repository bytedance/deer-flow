"""Durable snapshots and hidden updates across real middleware/replay boundaries."""

import asyncio
import json
from copy import deepcopy

import httpx
import pytest
from _agent_e2e_helpers import FakeToolCallingModel
from fastapi import HTTPException
from langchain.agents import create_agent
from langchain.agents.middleware.types import ExtendedModelResponse, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from deerflow.agents.middlewares.delegation_ledger import _OMITTED_LEGACY_DESCRIPTION, render_delegation_sections
from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware, _render_data_block, _section_digest
from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
from deerflow.agents.middlewares.model_response import last_ai_message
from deerflow.agents.middlewares.pii_redaction_middleware import PiiRedactionMiddleware, redact_text
from deerflow.agents.thread_state import ThreadState
from deerflow.config.app_config import AppConfig, LlmCallConfig
from deerflow.config.pii_redaction_config import PiiRedactionConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.runtime.context_keys import CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY
from deerflow.runtime.serialization import serialize
from deerflow.subagents.status_contract import make_subagent_additional_kwargs


class RecordingModel(FakeToolCallingModel):
    received: list[list] = []

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.received.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _request_view(messages):
    return [(message.type, message.content) for message in messages]


@pytest.mark.parametrize("count", [1, 10], ids=["excerpt-cap", "shared-budget"])
def test_compacted_task_redacts_email_before_excerpt_cut(count):
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    entries = [{"id": f"call-{i}", "description": "research", "subagent_type": "general-purpose", "status": "completed", "result_ref": f"result-{i}", "result_brief": "x" * 500} for i in range(count)]
    # Measure the newest task's share without coupling the test to ledger wording.
    probe = render_delegation_sections(entries, active_result_refs=set())["delegation_excerpts"]
    cut = len(probe.splitlines()[1].split(" -> ")[1].removesuffix("..."))
    assert cut == 400 if count == 1 else 140 < cut < 400
    email = "alex.smith@example.com"
    prefix = "x" * (cut - len("alex.smith@example") - 1) + " "
    brief = prefix + email + " trailing evidence"
    entries[-1]["result_brief"] = brief

    model = RecordingModel(responses=[AIMessage(content="ok")])
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState)
    result = agent.invoke({"messages": [HumanMessage(content="continue")], "summary_text": "earlier work", "delegations": entries})

    visible = "\n".join(str(message.content) for message in model.received[-1])
    assert "alex.smith" not in visible
    assert redact_text(brief, policy)[:cut] + "..." in visible
    assert result["delegations"][-1]["result_brief"] == brief


@pytest.mark.parametrize("case", ["result-head", "result-tail", "acceptance-gap"])
def test_delegation_ledger_redacts_pii_before_compact_and_acceptance_cuts(case):
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    email = "alex.smith@example.com"
    entry = {"id": "call-pii", "description": "research", "subagent_type": "general-purpose", "status": "completed", "result_ref": "result-pii"}
    if case == "result-head":
        raw_value = "x" * (80 - len("alex.smith@example") - 1) + " " + email + " " + "y" * 100
        entry["result_brief"] = raw_value
    elif case == "result-tail":
        raw_value = "x" * 120 + " " + email + " " + "y" * (35 - len("@example.com") - 1)
        entry["result_brief"] = raw_value
    else:
        criterion = "x" * (106 - len("alex.smith@example") - 1) + " " + email + " " + "y" * 100
        detail = "x" * (80 - len("alex.smith@example") - 1) + " " + email + " " + "y" * 100
        entry["acceptance_verdict"] = {
            "source": "acceptance_checklist",
            "requirement": "delegation_acceptance_criteria",
            "leaves": [{"criterion": criterion, "family": "tests_passed", "checked": True, "holds": False, "detail": detail}],
            "unchecked": [],
            "all_hold": False,
        }

    model = RecordingModel(responses=[AIMessage(content="ok")])
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState)
    result = agent.invoke({"messages": [HumanMessage(content="continue")], "summary_text": "earlier work", "delegations": [entry]})

    visible = "\n".join(str(message.content) for message in model.received[-1])
    snapshot = result["durable_context_snapshot"]["content"]
    assert "alex.smith" not in visible and "example.com" not in visible
    assert "alex.smith" not in snapshot and "example.com" not in snapshot
    if case in ("result-head", "result-tail"):
        assert result["delegations"][-1]["result_brief"] == raw_value
    else:
        assert result["delegations"][-1]["acceptance_verdict"]["leaves"][0]["criterion"] == criterion
        assert result["delegations"][-1]["acceptance_verdict"]["leaves"][0]["detail"] == detail


@pytest.mark.parametrize("field", ["description", "prompt"])
def test_task_description_and_fallback_prompt_redact_before_capture_cut(field):
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    email_off = PiiRedactionConfig(enabled=True, redact_email=False, token_secret="synthetic-redaction-test-key")
    email = "sample.owner@example.com"
    raw_text = "x" * (200 - len("sample.owner@example") - 1) + " " + email + " trailing-after-cut"
    args = {"subagent_type": "general-purpose", "prompt": raw_text} if field == "prompt" else {"description": raw_text, "prompt": "do work", "subagent_type": "general-purpose"}
    dispatch = AIMessage(id="ai-task", content="", tool_calls=[{"name": "task", "args": args, "id": "call-desc-pii", "type": "tool_call"}])
    reply = ToolMessage(
        id="tm-task",
        content="Task Succeeded. Result: done",
        tool_call_id="call-desc-pii",
        additional_kwargs=make_subagent_additional_kwargs("completed", result="done"),
    )

    config = {"configurable": {"thread_id": f"task-desc-pii-{field}"}}
    saver = InMemorySaver()
    model = RecordingModel(responses=[AIMessage(content="ok")] * 3)
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
    result = agent.invoke({"messages": [HumanMessage(content="go"), dispatch, reply]}, config)

    placeholder = redact_text(email, policy)
    assert result["delegations"][-1]["description"] == raw_text
    assert "sample.owner" not in result["durable_context_snapshot"]["content"]
    assert "example.com" not in result["durable_context_snapshot"]["content"]
    assert placeholder in result["durable_context_snapshot"]["content"]
    for message in model.received[-1]:
        if isinstance(message, HumanMessage) and message.additional_kwargs.get("durable_context_data"):
            assert "sample.owner" not in str(message.content)
            assert "@example" not in str(message.content)
            assert "trailing-after-cut" not in str(message.content)
            assert placeholder in str(message.content)

    # Remove the original task messages and confirm a follow-up stays redacted.
    agent.update_state(config, {"messages": [RemoveMessage(id="ai-task"), RemoveMessage(id="tm-task")]})
    agent.invoke({"messages": [HumanMessage(content="continue after removal")]}, config)
    for message in model.received[-1]:
        assert "sample.owner" not in str(message.content)
        assert "@example" not in str(message.content)
    assert any(placeholder in str(message.content) for message in model.received[-1])

    # Capture under redact_email=False, remove task messages, then enable email redaction.
    policy_config = {"configurable": {"thread_id": f"task-desc-policy-switch-{field}"}}
    policy_saver = InMemorySaver()
    weak_model = RecordingModel(responses=[AIMessage(content="weak")])
    weak_agent = create_agent(model=weak_model, tools=[], middleware=[DurableContextMiddleware(pii_redaction_config=email_off)], state_schema=ThreadState, checkpointer=policy_saver)
    weak_result = weak_agent.invoke({"messages": [HumanMessage(content="go"), dispatch, reply]}, policy_config)
    assert weak_result["delegations"][-1]["description"] == raw_text
    assert "sample.owner@example" in weak_result["durable_context_snapshot"]["content"]
    weak_agent.update_state(policy_config, {"messages": [RemoveMessage(id="ai-task"), RemoveMessage(id="tm-task")]})

    strong_model = RecordingModel(responses=[AIMessage(content="strong")])
    strong_agent = create_agent(model=strong_model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=policy_saver)
    strong_agent.invoke({"messages": [HumanMessage(content="resume with email redaction")]}, policy_config)
    for message in strong_model.received[-1]:
        assert "sample.owner" not in str(message.content)
        assert "@example" not in str(message.content)
    assert any(placeholder in str(message.content) for message in strong_model.received[-1])


@pytest.mark.parametrize("history_blocks", [False, True], ids=["text", "content-blocks"])
def test_replay_omits_stale_prefixed_delegation_snapshot_and_update_without_mutating_state(history_blocks):
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    email_a = "alpha.owner@example.com"
    email_b = "beta.owner@example.com"
    brief_a = "x" * (80 - len("alpha.owner@example") - 1) + " " + email_a + " " + "a" * 340
    brief_b = "x" * (80 - len("beta.owner@example") - 1) + " " + email_b + " " + "b" * 160
    entry_a = {"id": "call-a", "description": "research alpha", "subagent_type": "general-purpose", "status": "completed", "result_ref": "res-a", "result_brief": brief_a, "created_at": "2026-12-01T00:00:00Z"}
    entry_b = {"id": "call-b", "description": "research beta", "subagent_type": "general-purpose", "status": "completed", "result_ref": "res-b", "result_brief": brief_b, "created_at": "2026-12-01T00:01:00Z"}

    # Simulate a snapshot and hidden update saved before this fix (unredacted
    # cuts and no delegation_redaction stamp).
    prefix_snap_sections = {"summary": "## Conversation summary so far\nearlier summary kept", **render_delegation_sections([entry_a], active_result_refs=set())}
    prefix_snap_digests = {name: _section_digest(text) for name, text in prefix_snap_sections.items()}
    saved_snapshot = {"content": _render_data_block(prefix_snap_sections, replace=True), "sections": prefix_snap_digests}
    assert "alpha.owner@example" in saved_snapshot["content"]

    prefix_update_sections = render_delegation_sections([entry_a, entry_b], active_result_refs=set())
    prefix_update_digests = {name: _section_digest(text) for name, text in prefix_update_sections.items()}
    update_text = _render_data_block(prefix_update_sections, ["delegations"], replace=False)
    assert "alpha.owner@example" in update_text and "beta.owner@example" in update_text
    update_content = [{"type": "text", "text": update_text}] if history_blocks else update_text
    old_update = HumanMessage(
        id="old-delegation-update",
        content=update_content,
        additional_kwargs={"hide_from_ui": True, "durable_context_data": True, "durable_context_sections": prefix_update_digests},
    )

    config = {"configurable": {"thread_id": f"stale-delegation-replay-{history_blocks}"}}
    saver = InMemorySaver()
    model = RecordingModel(responses=[AIMessage(content="safe reply"), AIMessage(content="next reply")])
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
    agent.update_state(
        config,
        {
            "messages": [HumanMessage(content="turn 1", id="h1"), AIMessage(content="reply 1", id="a1"), old_update],
            "summary_text": "earlier summary kept",
            "delegations": [entry_a, entry_b],
            "durable_context_snapshot": deepcopy(saved_snapshot),
        },
    )

    result = agent.invoke({"messages": [HumanMessage(content="resume safely")]}, config)

    for message in model.received[-1]:
        text = str(message.content)
        assert "alpha.owner" not in text
        assert "beta.owner" not in text
        assert "@example" not in text
        assert "example.com" not in text
    visible = "\n".join(str(message.content) for message in model.received[-1])
    assert "earlier summary kept" in visible
    assert redact_text(email_a, policy) in visible
    assert redact_text(email_b, policy) in visible
    assert result["durable_context_snapshot"] == saved_snapshot
    assert result["delegations"] == [entry_a, entry_b]
    stored_update = next(message for message in result["messages"] if message.id == "old-delegation-update")
    assert stored_update.content == update_content

    agent.invoke({"messages": [HumanMessage(content="same policy next turn")]}, config)
    for message in model.received[-1]:
        assert "alpha.owner" not in str(message.content)
        assert "beta.owner" not in str(message.content)
    previous, current = map(_request_view, model.received[-2:])
    assert current[: len(previous)] == previous


def test_replay_fails_closed_when_stale_delegation_block_cannot_be_parsed():
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    email = "corrupt.owner@example.com"
    brief = "x" * (80 - len("corrupt.owner@example") - 1) + " " + email + " " + "z" * 160
    entry = {"id": "call-corrupt", "description": "research corrupt", "subagent_type": "general-purpose", "status": "completed", "result_ref": "res-corrupt", "result_brief": brief, "created_at": "2026-12-01T00:00:00Z"}
    corrupt_block = "<durable_context_update>\n## Work already delegated\n- [completed] research corrupt -> " + brief[:80] + "\n</durable_context_update>"
    corrupt_msg = HumanMessage(
        id="corrupt-update",
        content=corrupt_block,
        additional_kwargs={"hide_from_ui": True, "durable_context_data": True, "durable_context_sections": {}},
    )

    model = RecordingModel(responses=[AIMessage(content="safe")])
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState)
    result = agent.invoke({"messages": [HumanMessage(content="resume"), corrupt_msg], "delegations": [entry]})

    for message in model.received[-1]:
        assert "corrupt.owner" not in str(message.content)
        assert "@example" not in str(message.content)
    visible = "\n".join(str(message.content) for message in model.received[-1])
    assert redact_text(brief, policy)[:80] in visible
    stored = next(message for message in result["messages"] if message.id == "corrupt-update")
    assert stored.content == corrupt_block


def test_replay_omits_legacy_clipped_description_when_source_message_is_gone():
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    email = "sample.owner@example.com"
    brief_email = "brief.owner@example.com"
    clipped_description = ("x" * (200 - len("sample.owner@example") - 1) + " " + email + " trailing")[:200]
    assert clipped_description.endswith("sample.owner@example")
    brief = "kept result for " + brief_email + " " + "z" * 160
    legacy_entry = {
        "id": "call-legacy-clipped",
        "description": clipped_description,
        "subagent_type": "general-purpose",
        "status": "completed",
        "result_ref": "res-legacy",
        "result_brief": brief,
        "created_at": "2026-12-01T00:00:00Z",
    }
    stale_sections = {"summary": "## Conversation summary so far\nkept summary", **render_delegation_sections([legacy_entry], active_result_refs=set())}
    stale_digests = {name: _section_digest(text) for name, text in stale_sections.items()}
    saved_snapshot = {"content": _render_data_block(stale_sections, replace=True), "sections": stale_digests}
    assert "sample.owner@example" in saved_snapshot["content"]

    config = {"configurable": {"thread_id": "legacy-clipped-desc-gone"}}
    saver = InMemorySaver()
    model = RecordingModel(responses=[AIMessage(content="safe 1"), AIMessage(content="safe 2")])
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
    agent.update_state(
        config,
        {
            "messages": [HumanMessage(content="turn 1", id="h1"), AIMessage(content="reply 1", id="a1")],
            "summary_text": "kept summary",
            "delegations": [legacy_entry],
            "durable_context_snapshot": deepcopy(saved_snapshot),
        },
    )

    result = agent.invoke({"messages": [HumanMessage(content="resume without task messages")]}, config)
    visible = "\n".join(str(message.content) for message in model.received[-1])
    for message in model.received[-1]:
        assert "sample.owner" not in str(message.content)
        assert "@example" not in str(message.content)
        assert "brief.owner" not in str(message.content)
    assert "kept summary" in visible
    assert _OMITTED_LEGACY_DESCRIPTION in visible
    assert redact_text(brief_email, policy) in visible
    update_msg = next(message for message in result["messages"] if message.additional_kwargs.get("durable_context_data"))
    assert "email" in update_msg.additional_kwargs["durable_context_delegation_redaction"]
    assert _OMITTED_LEGACY_DESCRIPTION in str(update_msg.content)

    # Second resume under the same policy remains redacted and prefix-stable.
    agent.invoke({"messages": [HumanMessage(content="second resume")]}, config)
    for message in model.received[-1]:
        assert "sample.owner" not in str(message.content)
        assert "@example" not in str(message.content)
    previous, current = map(_request_view, model.received[-2:])
    assert current[: len(previous)] == previous


@pytest.mark.parametrize("field", ["description", "prompt"])
def test_replay_recovers_legacy_clipped_description_from_surviving_task_message(field):
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    email = "sample.owner@example.com"
    raw_text = "x" * (200 - len("sample.owner@example") - 1) + " " + email + " trailing-after-cut"
    clipped_description = raw_text[:200]
    args = {"subagent_type": "general-purpose", "prompt": raw_text} if field == "prompt" else {"description": raw_text, "prompt": "do work", "subagent_type": "general-purpose"}
    dispatch = AIMessage(id="ai-legacy", content="", tool_calls=[{"name": "task", "args": args, "id": "call-legacy-recover", "type": "tool_call"}])
    reply = ToolMessage(
        id="tm-legacy",
        content="Task Succeeded. Result: done",
        tool_call_id="call-legacy-recover",
        additional_kwargs=make_subagent_additional_kwargs("completed", result="done"),
    )
    legacy_entry = {
        "id": "call-legacy-recover",
        "run_id": "old-run",
        "dispatch_message_id": "ai-legacy",
        "description": clipped_description,
        "subagent_type": "general-purpose",
        "status": "completed",
        "result_ref": "tm-legacy",
        "result_brief": "done",
        "created_at": "2026-12-01T00:00:00Z",
    }
    stale_sections = render_delegation_sections([legacy_entry], active_result_refs=set())
    stale_digests = {name: _section_digest(text) for name, text in stale_sections.items()}
    saved_snapshot = {"content": _render_data_block(stale_sections, replace=True), "sections": stale_digests}

    config = {"configurable": {"thread_id": f"legacy-recover-{field}"}}
    saver = InMemorySaver()
    model = RecordingModel(responses=[AIMessage(content="recovered 1"), AIMessage(content="recovered 2")])
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver, context_schema=dict)
    agent.update_state(
        config,
        {
            "messages": [HumanMessage(content="turn 1", id="h1", additional_kwargs={"run_id": "old-run"}), dispatch, reply],
            "delegations": [legacy_entry],
            "durable_context_snapshot": deepcopy(saved_snapshot),
        },
    )

    result = agent.invoke({"messages": [HumanMessage(content="resume new run", id="h2", additional_kwargs={"run_id": "new-run"})]}, config, context={"run_id": "new-run"})
    placeholder = redact_text(email, policy)
    visible = "\n".join(str(message.content) for message in model.received[-1])
    assert "sample.owner" not in visible
    assert "@example" not in visible
    assert _OMITTED_LEGACY_DESCRIPTION not in visible
    assert placeholder in visible
    assert result["delegations"][0]["description"] == raw_text
    assert result["delegations"][0]["description_complete"] is True

    # Removing the original task messages afterwards keeps the placeholder intact.
    agent.update_state(config, {"messages": [RemoveMessage(id="ai-legacy"), RemoveMessage(id="tm-legacy")]})
    agent.invoke({"messages": [HumanMessage(content="follow-up after removal", id="h3", additional_kwargs={"run_id": "third-run"})]}, config, context={"run_id": "third-run"})
    visible_after = "\n".join(str(message.content) for message in model.received[-1])
    assert "sample.owner" not in visible_after
    assert "@example" not in visible_after
    assert _OMITTED_LEGACY_DESCRIPTION not in visible_after
    assert placeholder in visible_after


def test_replay_fails_closed_for_stale_snapshot_with_partial_section_digests():
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    email = "partial.owner@example.com"
    brief = "x" * (80 - len("partial.owner@example") - 1) + " " + email + " " + "z" * 340
    entry = {"id": "call-partial", "description": "research partial", "subagent_type": "general-purpose", "status": "completed", "result_ref": "res-partial", "result_brief": brief, "created_at": "2026-12-01T00:00:00Z"}
    full_sections = {"summary": "## Conversation summary so far\nkept summary value", **render_delegation_sections([entry], active_result_refs=set())}
    # Retain only the unrelated summary digest to simulate a partially recorded map.
    partial_digests = {"summary": _section_digest(full_sections["summary"])}
    saved_snapshot = {"content": _render_data_block(full_sections, replace=True), "sections": partial_digests}
    assert "partial.owner@example" in saved_snapshot["content"]

    config = {"configurable": {"thread_id": "stale-partial-digests"}}
    saver = InMemorySaver()
    model = RecordingModel(responses=[AIMessage(content="safe 1"), AIMessage(content="safe 2")])
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
    agent.update_state(
        config,
        {
            "messages": [HumanMessage(content="turn 1", id="h1"), AIMessage(content="reply 1", id="a1")],
            "summary_text": "kept summary value",
            "delegations": [entry],
            "durable_context_snapshot": deepcopy(saved_snapshot),
        },
    )

    result = agent.invoke({"messages": [HumanMessage(content="resume safely")]}, config)
    for message in model.received[-1]:
        assert "partial.owner" not in str(message.content)
        assert "@example" not in str(message.content)
    visible = "\n".join(str(message.content) for message in model.received[-1])
    assert "kept summary value" in visible
    assert redact_text(email, policy) in visible
    refresh = next(message for message in result["messages"] if message.additional_kwargs.get("durable_context_data"))
    assert str(refresh.content).startswith("<durable_context_data>\n")
    assert result["durable_context_snapshot"] == saved_snapshot

    agent.invoke({"messages": [HumanMessage(content="next turn")]}, config)
    for message in model.received[-1]:
        assert "partial.owner" not in str(message.content)
        assert "@example" not in str(message.content)
    previous, current = map(_request_view, model.received[-2:])
    assert current[: len(previous)] == previous


def test_stale_summary_only_snapshot_mentioning_delegation_heading_is_preserved():
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    summary = "Notes\n\n## Work already delegated\nQuoted summary paragraph."
    summary_section = f"## Conversation summary so far\n{summary}"
    saved_snapshot = {"content": _render_data_block({"summary": summary_section}, replace=True), "sections": {"summary": _section_digest(summary_section)}}

    model = RecordingModel(responses=[AIMessage(content="ok")])
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState)
    agent.invoke({"messages": [HumanMessage(content="resume")], "summary_text": summary, "durable_context_snapshot": saved_snapshot})

    visible = "\n".join(str(message.content) for message in model.received[-1])
    assert "Quoted summary paragraph." in visible


@pytest.mark.parametrize("async_call", [False, True], ids=["sync", "async"])
def test_valid_snapshot_response_survives_the_error_handling_wrapper(async_call):
    model = RecordingModel(responses=[AIMessage(content="valid model reply")] * 3)
    app_config = AppConfig(sandbox=SandboxConfig(use="test"), llm_call=LlmCallConfig(retry_max_attempts=2, retry_base_delay_ms=1, retry_cap_delay_ms=1))
    agent = create_agent(
        model=model,
        tools=[],
        middleware=[LLMErrorHandlingMiddleware(app_config=app_config), DurableContextMiddleware()],
        state_schema=ThreadState,
    )
    inputs = {"messages": [HumanMessage(content="continue")], "summary_text": "existing summary"}

    result = asyncio.run(agent.ainvoke(inputs)) if async_call else agent.invoke(inputs)

    assert result["messages"][-1].content == "valid model reply"
    assert len(model.received) == 1
    assert "existing summary" in result["durable_context_snapshot"]["content"]


@pytest.mark.parametrize("messages", [[AIMessage(content="reply")], [AIMessage(content="earlier"), HumanMessage(content="hidden"), AIMessage(content="latest")]])
def test_last_ai_message_reads_the_extended_response_without_losing_its_command(messages):
    response = ExtendedModelResponse(model_response=ModelResponse(result=messages), command=Command(update={"durable_context_snapshot": {"content": "snapshot"}}))

    assert last_ai_message(response) is messages[-1]
    assert response.command.update["durable_context_snapshot"] == {"content": "snapshot"}


@pytest.mark.parametrize("history_blocks", [False, True], ids=["text", "content-blocks"])
@pytest.mark.parametrize("old_policy_enabled", [False, True], ids=["enable-policy", "enable-detector"])
def test_policy_change_redacts_the_frozen_snapshot_and_persisted_updates(old_policy_enabled, history_blocks):
    config = {"configurable": {"thread_id": "durable-policy-transition"}}
    saver = InMemorySaver()
    old_policy = PiiRedactionConfig(enabled=old_policy_enabled, redact_email=False, token_secret="synthetic-redaction-test-key")
    before_model = RecordingModel(responses=[AIMessage(content="saved reply")] * 2)
    old_agent = create_agent(model=before_model, tools=[], middleware=[DurableContextMiddleware(pii_redaction_config=old_policy)], state_schema=ThreadState, checkpointer=saver)
    old_agent.invoke({"messages": [HumanMessage(content="first")], "summary_text": "contact alpha.person@example.test"}, config)
    old_agent.invoke({"messages": [HumanMessage(content="second")], "summary_text": "contact beta.person@example.test"}, config)
    if history_blocks:
        history = old_agent.get_state(config).values["messages"]
        old_agent.update_state(config, {"messages": [message.model_copy(update={"content": [{"type": "text", "text": message.content}]}) for message in history if message.additional_kwargs.get("durable_context_data")]})
    saved = old_agent.get_state(config).values
    snapshot = deepcopy(saved["durable_context_snapshot"])
    old_updates = {message.id: message.content for message in saved["messages"] if message.additional_kwargs.get("durable_context_data")}
    assert old_updates and "alpha.person@example.test" in snapshot["content"]
    assert any("beta.person@example.test" in str(content) for content in old_updates.values())

    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    model = RecordingModel(responses=[AIMessage(content="safe reply")] * 2)
    agent = create_agent(model=model, tools=[], middleware=[PiiRedactionMiddleware(policy), DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
    result = agent.invoke({"messages": [HumanMessage(content="resume safely")]}, config)

    visible = "\n".join(str(message.content) for message in model.received[-1])
    assert "alpha.person@example.test" not in visible
    assert "beta.person@example.test" not in visible
    assert redact_text("alpha.person@example.test", policy) in visible
    assert redact_text("beta.person@example.test", policy) in visible
    assert result["durable_context_snapshot"] == snapshot
    assert {message.id: message.content for message in result["messages"] if message.id in old_updates} == old_updates

    agent.invoke({"messages": [HumanMessage(content="same policy")]}, config)
    previous, current = map(_request_view, model.received[-2:])
    assert current[: len(previous)] == previous


@pytest.mark.parametrize(
    "snapshot",
    [
        {},
        {"content": [], "sections": {}},
        {"content": "invalid checkpoint", "sections": []},
        {"content": "invalid checkpoint", "sections": {"summary": 7}},
        {"content": False, "sections": {}},
    ],
)
def test_malformed_restored_snapshot_is_rebuilt_from_current_state(snapshot):
    model = RecordingModel(responses=[AIMessage(content="recovered reply")])
    agent = create_agent(model=model, tools=[], middleware=[DurableContextMiddleware()], state_schema=ThreadState)

    result = agent.invoke({"messages": [HumanMessage(content="resume")], "summary_text": "current durable summary", "durable_context_snapshot": snapshot})

    assert result["messages"][-1].content == "recovered reply"
    rebuilt = result["durable_context_snapshot"]
    assert isinstance(rebuilt["content"], str)
    assert "current durable summary" in rebuilt["content"]
    assert isinstance(rebuilt["sections"], dict)
    assert all(isinstance(value, str) for value in rebuilt["sections"].values())
    assert not any("invalid checkpoint" in str(message.content) for message in model.received[-1])


@pytest.mark.parametrize("boundary", ["run", "state"])
def test_external_writers_cannot_set_the_durable_snapshot(boundary):
    from app.gateway.services import normalize_input, strip_server_owned_state_metadata

    transform = normalize_input if boundary == "run" else strip_server_owned_state_metadata
    with pytest.raises(HTTPException) as error:
        transform({"durable_context_snapshot": {"content": "synthetic caller data", "sections": {}}})

    assert error.value.status_code == 400
    assert "durable_context_snapshot" in error.value.detail
    assert "synthetic caller data" not in error.value.detail


def test_a_resumed_run_does_not_treat_its_hidden_update_as_a_new_user_turn():
    model = RecordingModel(responses=[AIMessage(content="first reply", id="reply-1"), AIMessage(content="resumed reply", id="reply-2")])
    agent = create_agent(model=model, tools=[], middleware=[DurableContextMiddleware()], state_schema=ThreadState, checkpointer=InMemorySaver(), context_schema=dict)
    config = {"configurable": {"thread_id": "durable-resume"}}
    delegation = {"id": "old-call", "run_id": "original-run", "description": "still active", "subagent_type": "general-purpose", "status": "in_progress", "created_at": "2026-11-12T00:00:00Z"}
    agent.invoke({"messages": [HumanMessage(content="original request", id="user-1", additional_kwargs={"run_id": "original-run"})], "delegations": [delegation]}, config, context={"run_id": "original-run"})
    agent.update_state(config, {"summary_text": "new checkpoint observation"})
    previous = agent.get_state(config).values
    context = {"run_id": "resumed-run", CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY: frozenset(message.id for message in previous["messages"])}

    result = agent.invoke({"messages": []}, config, context=context)

    assert any(message.additional_kwargs.get("durable_context_data") for message in result["messages"])
    assert result["delegations"][0]["status"] == "in_progress"
    assert result["delegations"][0]["run_id"] == "original-run"


@pytest.mark.parametrize("node", ["model", "DurableContextMiddleware.before_model"])
def test_updates_stream_filters_internal_channels_only_at_the_node_boundary(node):
    raw = {
        node: {"durable_context_snapshot": {"content": "checkpoint-only"}, "summary_text": "public summary", "payload": {"durable_context_snapshot": "ordinary application data"}, "messages": [AIMessage(content="public reply")]},
        "__interrupt__": ({"value": "approve", "id": "pause"},),
    }
    original = deepcopy(raw)

    result = serialize(raw, mode="updates")

    assert "durable_context_snapshot" not in result[node]
    assert result[node]["summary_text"] == "public summary"
    assert result[node]["payload"]["durable_context_snapshot"] == "ordinary application data"
    assert result[node]["messages"][0]["content"] == "public reply"
    assert result["__interrupt__"] == [{"value": "approve", "id": "pause"}]
    assert raw == original


@pytest.mark.parametrize("history_format", ["text", "text-blocks", "string-blocks"])
def test_artifact_injection_switch_filters_replayed_history_without_rewriting_state(history_format):
    config = {"configurable": {"thread_id": f"artifact-switch-{history_format}"}}
    saver = InMemorySaver()
    first = {
        "handle": "artifact-handle-1",
        "display_name": "first-artifact\n\n## Details",
        "artifact_type": "file",
        "tool_name": "write_file",
        "mime_type": "text/plain",
        "real_ref": "synthetic-first",
    }
    second = {
        "handle": "artifact-handle-2",
        "display_name": "second-artifact\n## Results",
        "artifact_type": "file",
        "tool_name": "write_file",
        "mime_type": "text/plain",
        "real_ref": "synthetic-second",
    }
    old_model = RecordingModel(responses=[AIMessage(content="saved reply")] * 2)
    old_agent = create_agent(model=old_model, tools=[], middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
    old_agent.invoke({"messages": [HumanMessage(content="first")], "tool_artifacts": [first]}, config)
    old_agent.invoke({"messages": [HumanMessage(content="second")], "tool_artifacts": [first, second]}, config)
    if history_format != "text":
        history = old_agent.get_state(config).values["messages"]
        updates = []
        for message in history:
            if message.additional_kwargs.get("durable_context_data"):
                block = {"type": "text", "text": message.content} if history_format == "text-blocks" else message.content
                updates.append(message.model_copy(update={"content": [block]}))
        old_agent.update_state(config, {"messages": updates})
    saved = old_agent.get_state(config).values
    snapshot = deepcopy(saved["durable_context_snapshot"])
    old_updates = {message.id: message.content for message in saved["messages"] if message.additional_kwargs.get("durable_context_data")}
    assert "artifact-handle-1" in snapshot["content"]
    assert any("artifact-handle-2" in str(content) for content in old_updates.values())

    resumed_model = RecordingModel(responses=[AIMessage(content="resumed reply")] * 2)
    resumed = create_agent(model=resumed_model, tools=[], middleware=[DurableContextMiddleware(inject_tool_artifacts=False)], state_schema=ThreadState, checkpointer=saver)
    result = resumed.invoke({"messages": [HumanMessage(content="resume without artifacts")]}, config)
    resumed.invoke({"messages": [HumanMessage(content="keep artifacts hidden")]}, config)

    for received in resumed_model.received[-2:]:
        visible = "\n".join(str(message.content) for message in received)
        assert "artifact-handle-1" not in visible
        assert "artifact-handle-2" not in visible
        assert "first-artifact" not in visible
        assert "second-artifact" not in visible
        assert "## Available artifact handles" not in visible
    assert result["durable_context_snapshot"] == snapshot
    assert result["tool_artifacts"] == saved["tool_artifacts"]
    assert {message.id: message.content for message in result["messages"] if message.id in old_updates} == old_updates


@pytest.mark.parametrize("artifact_turn", [1, 2], ids=["frozen-anchor", "retained-update"])
def test_responses_api_replays_projected_durable_context(artifact_turn):
    payloads = []

    def respond(request):
        assert request.url.path == "/v1/responses"
        payloads.append(json.loads(request.content))
        turn = len(payloads)
        return httpx.Response(
            200,
            json={
                "id": f"resp_{turn}",
                "object": "response",
                "model": "gpt-4.1",
                "created_at": 0,
                "status": "completed",
                "output": [{"type": "message", "id": f"msg_{turn}", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "Done", "annotations": []}]}],
            },
        )

    config = {"configurable": {"thread_id": "durable-responses-replay"}}
    saver = InMemorySaver()
    artifact = {
        "handle": "sample-artifact-handle",
        "display_name": "sample.txt",
        "artifact_type": "file",
        "tool_name": "write_file",
        "mime_type": "text/plain",
        "real_ref": "synthetic-sample",
    }
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        original = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        for turn in (1, 2):
            state = {"messages": [HumanMessage(content=f"Turn {turn}")], "summary_text": "Keep this summary"}
            if turn == artifact_turn:
                state["tool_artifacts"] = [artifact]
            original.invoke(state, config)
        saved_replies = [message for message in original.get_state(config).values["messages"] if isinstance(message, AIMessage)]

        resumed = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=False)], state_schema=ThreadState, checkpointer=saver)
        resumed.invoke({"messages": [HumanMessage(content="Continue with the summary")]}, config)
        restored_replies = [message for message in resumed.get_state(config).values["messages"] if isinstance(message, AIMessage)]

    assert payloads[1]["previous_response_id"] == "resp_1"
    assert "sample-artifact-handle" in json.dumps(payloads[artifact_turn - 1]["input"])
    assert [message.response_metadata["id"] for message in saved_replies] == ["resp_1", "resp_2"]
    assert restored_replies[:-1] == saved_replies

    replay = payloads[2]
    assert "previous_response_id" not in replay
    user_inputs = [item["content"] for item in replay["input"] if item.get("role") == "user"]
    assert "Turn 1" in user_inputs
    assert "Continue with the summary" in user_inputs
    assert any("Keep this summary" in content for content in user_inputs)
    assert "sample-artifact-handle" not in json.dumps(replay["input"])


@pytest.mark.parametrize("history_blocks", [False, True], ids=["text", "content-blocks"])
def test_task_continuity_switch_filters_replayed_notes_without_rewriting_state(history_blocks):
    config = {"configurable": {"thread_id": f"task-notes-switch-{history_blocks}"}}
    saver = InMemorySaver()
    old_model = RecordingModel(responses=[AIMessage(content="saved reply")] * 2)
    old_agent = create_agent(model=old_model, tools=[], middleware=[DurableContextMiddleware(task_continuity_enabled=True)], state_schema=ThreadState, checkpointer=saver)
    old_agent.invoke(
        {
            "messages": [HumanMessage(content="first")],
            "summary_text": "kept summary",
            "task_notes": {"next": {"content": "first-private-note", "source_ids": [], "authority": "model_report"}},
        },
        config,
    )
    old_agent.invoke(
        {
            "messages": [HumanMessage(content="second")],
            "task_notes": {"next": {"content": "second-private-note", "source_ids": [], "authority": "model_report"}},
        },
        config,
    )
    if history_blocks:
        history = old_agent.get_state(config).values["messages"]
        old_agent.update_state(config, {"messages": [message.model_copy(update={"content": [{"type": "text", "text": message.content}]}) for message in history if message.additional_kwargs.get("durable_context_data")]})
    saved = old_agent.get_state(config).values
    snapshot = deepcopy(saved["durable_context_snapshot"])
    old_updates = {message.id: message.content for message in saved["messages"] if message.additional_kwargs.get("durable_context_data")}
    assert "first-private-note" in snapshot["content"]
    assert any("second-private-note" in str(content) for content in old_updates.values())

    resumed_model = RecordingModel(responses=[AIMessage(content="resumed reply")] * 2)
    resumed = create_agent(model=resumed_model, tools=[], middleware=[DurableContextMiddleware(task_continuity_enabled=False)], state_schema=ThreadState, checkpointer=saver)
    resumed.invoke({"messages": [HumanMessage(content="resume without task notes")]}, config)
    result = resumed.invoke({"messages": [HumanMessage(content="keep task notes hidden")]}, config)

    for received in resumed_model.received[-2:]:
        visible = "\n".join(str(message.content) for message in received)
        assert "first-private-note" not in visible
        assert "second-private-note" not in visible
        assert "## Task working notes" not in visible
        assert "Task working notes are model reports" not in visible
        assert "kept summary" in visible
    assert result["durable_context_snapshot"] == snapshot
    assert result["task_notes"] == saved["task_notes"]
    assert {message.id: message.content for message in result["messages"] if message.id in old_updates} == old_updates


@pytest.mark.parametrize(
    ("setting", "heading"),
    [("inject_tool_artifacts", "## Available artifact handles"), ("task_continuity_enabled", "## Task working notes")],
)
def test_disabled_projection_preserves_summary_headings_without_a_section_digest(setting, heading):
    config = {"configurable": {"thread_id": setting}}
    saver = InMemorySaver()
    model = RecordingModel(responses=[AIMessage(content="recorded reply")] * 3)
    agent = create_agent(
        model=model,
        tools=[],
        middleware=[DurableContextMiddleware(**{setting: False})],
        state_schema=ThreadState,
        checkpointer=saver,
    )
    first = f"Planning summary\n\n{heading}\nFirst summary paragraph."
    second = f"Updated summary\n\n{heading}\nSecond summary paragraph."
    agent.invoke({"messages": [HumanMessage(content="first")], "summary_text": first}, config)
    agent.invoke({"messages": [HumanMessage(content="second")], "summary_text": second}, config)
    result = agent.invoke({"messages": [HumanMessage(content="resume")]}, config)

    visible = "\n".join(str(message.content) for message in model.received[-1])
    assert first in visible
    assert second in visible
    assert result["summary_text"] == second
    assert set(result["durable_context_snapshot"]["sections"]) == {"summary"}
