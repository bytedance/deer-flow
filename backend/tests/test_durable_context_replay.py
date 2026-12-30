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
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from deerflow.agents.middlewares.delegation_ledger import _OMITTED_LEGACY_DESCRIPTION, render_delegation_sections
from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware, _render_data_block, _section_digest
from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
from deerflow.agents.middlewares.model_length_finish_reason_middleware import ModelLengthFinishReasonMiddleware
from deerflow.agents.middlewares.model_response import last_ai_message
from deerflow.agents.middlewares.pii_redaction_middleware import PiiRedactionMiddleware, redact_text
from deerflow.agents.thread_state import ThreadState
from deerflow.config.app_config import AppConfig, LlmCallConfig
from deerflow.config.pii_redaction_config import PiiRedactionConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.models.openai_response import GuardedChatOpenAI
from deerflow.runtime.context_keys import CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY
from deerflow.runtime.serialization import serialize
from deerflow.subagents.status_contract import make_subagent_additional_kwargs
from deerflow.tools.artifact_registry import ARTIFACT_RENDER_HEADING, ARTIFACT_RENDER_UPDATE_HEADING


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


def _sse_response(events: list[dict]) -> bytes:
    for index, event in enumerate(events):
        event["sequence_number"] = index
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def _truncated_responses_stream(response_id: str) -> bytes:
    """A Responses stream cut mid tool call, before ``response.completed``."""
    args = json.dumps({"path": "/mnt/user-data/outputs/a.txt", "content": "hello"})
    item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "write_file", "arguments": args, "status": "completed"}
    response = {
        "id": response_id,
        "object": "response",
        "created_at": 1,
        "model": "gpt-4.1",
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "output": [item],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {"input_tokens": 1, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 1, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 2},
    }
    cut = args[:12]
    events = [
        {"type": "response.created", "response": {**response, "status": "in_progress", "output": [], "usage": None}},
        {"type": "response.output_item.added", "output_index": 0, "item": {**item, "arguments": "", "status": "in_progress"}},
    ]
    events += [{"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "fc_1", "delta": cut[index : index + 5]} for index in range(0, len(cut), 5)]
    return _sse_response(events)


def _responses_transport(payloads: list[dict]) -> httpx.MockTransport:
    """Record Responses API payloads and return sequential ``resp_N`` replies."""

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

    return httpx.MockTransport(respond)


def _artifact(handle: str, name: str, *, mime_type: str | None = None) -> dict:
    entry = {"handle": handle, "display_name": name, "artifact_type": "file", "tool_name": "write_file", "real_ref": f"/mnt/user-data/outputs/{name}"}
    if mime_type:
        entry["mime_type"] = mime_type
    return entry


@tool
def write_file(path: str) -> str:
    """Write a file."""
    return path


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
    with httpx.Client(transport=_responses_transport(payloads)) as client:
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


def test_responses_api_receives_changed_artifact_rows_while_the_checkpoint_keeps_the_full_list():
    payloads = []

    config = {"configurable": {"thread_id": "durable-artifact-delta-responses"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        agent = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        agent.invoke({"messages": [HumanMessage(content="Turn 1")], "tool_artifacts": [_artifact("art_00000001", "a.txt", mime_type="text/plain")]}, config)
        agent.invoke({"messages": [HumanMessage(content="Turn 2")], "tool_artifacts": [_artifact("art_00000001", "a.txt", mime_type="text/plain"), _artifact("art_00000002", "b.txt", mime_type="text/plain")]}, config)
        stored = [str(message.content) for message in agent.get_state(config).values["messages"] if message.additional_kwargs.get("durable_context_data")]

    assert payloads[1]["previous_response_id"] == "resp_1"
    second_input = json.dumps(payloads[1]["input"])
    # The delta rule is already in the chain before the first delta is sent.
    first_system = next(item["content"] for item in payloads[0]["input"] if item.get("role") == "system")
    assert '"Artifact handle changes" adds or replaces only the listed handles.' in first_system
    assert ARTIFACT_RENDER_UPDATE_HEADING in second_input
    assert "art_00000002" in second_input
    assert "art_00000001" not in second_input
    # The checkpoint keeps the full recovery format, not the projected delta.
    assert stored and ARTIFACT_RENDER_HEADING in stored[-1]
    assert "art_00000001" in stored[-1] and "art_00000002" in stored[-1]


def test_responses_api_replays_a_rebuilt_anchor_over_a_resumed_chain():
    """A rebuilt anchor must replay once before later deltas rely on it (#9392).

    Resuming a checkpoint that has a prior Responses id but no
    ``durable_context_snapshot`` builds a fresh anchor. The anchor is inserted
    after the system prompt, i.e. *before* the chained assistant reply, so an
    adapter that resumes from the last response id would send only the new user
    message and drop the anchor's artifacts from every later request. The first
    rebuilt-anchor call must therefore replay the full projected history so the
    anchor reaches the provider and joins the stored chain.
    """
    payloads = []

    a = _artifact("art_00000001", "a.txt")
    b = _artifact("art_00000002", "b.txt")
    c = _artifact("art_00000003", "c.txt")
    config = {"configurable": {"thread_id": "durable-anchor-resume-chain"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        agent = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        agent.invoke({"messages": [HumanMessage(content="Turn 1")], "summary_text": "Kept summary"}, config)
        # Resume an older checkpoint: the assistant reply still anchors the chain,
        # but the frozen snapshot the middleware would have written is gone.
        agent.update_state(config, {"durable_context_snapshot": None})
        agent.invoke({"messages": [HumanMessage(content="Turn 2")], "summary_text": "Kept summary", "tool_artifacts": [a]}, config)
        agent.invoke({"messages": [HumanMessage(content="Turn 3")], "summary_text": "Kept summary", "tool_artifacts": [a, b]}, config)
        agent.invoke({"messages": [HumanMessage(content="Turn 4")], "summary_text": "Kept summary", "tool_artifacts": [a, b, c]}, config)

    # The rebuilt-anchor call replays in full and actually sends artifact A.
    rebuilt = payloads[1]
    assert "previous_response_id" not in rebuilt
    assert "art_00000001" in json.dumps(rebuilt["input"])
    # Later calls chain again; A stays in the provider's stored chain rather than
    # silently dropping out, and each new handle is still delivered.
    assert payloads[2]["previous_response_id"] == "resp_2"
    assert payloads[3]["previous_response_id"] == "resp_3"
    assert "art_00000002" in json.dumps(payloads[2]["input"])
    assert "art_00000003" in json.dumps(payloads[3]["input"])
    assert "art_00000001" in json.dumps(payloads[1:])  # delivered once, then kept by the chain


def test_responses_api_keeps_full_lists_when_an_empty_snapshot_resumes_an_old_chain():
    """An older chain resumed with an empty snapshot keeps the full-list protocol (#9392)."""
    payloads = []

    a = _artifact("art_00000001", "a.txt")
    b = _artifact("art_00000002", "b.txt")
    c = _artifact("art_00000003", "c.txt")
    config = {"configurable": {"thread_id": "durable-empty-anchor-resume"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        original = create_agent(model, tools=[write_file], middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        original.invoke({"messages": [HumanMessage(content="Turn 1")]}, config)
        assert "previous_response_id" not in payloads[0]
        # Simulate an older thread saved before durable snapshots existed: the
        # assistant reply anchors a response chain but there is no snapshot.
        original.update_state(config, {"durable_context_snapshot": None})
        resumed = create_agent(model, tools=[write_file], middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        resumed.invoke({"messages": [HumanMessage(content="Turn 2")]}, config)
        resumed.invoke({"messages": [HumanMessage(content="Turn 3")], "tool_artifacts": [a]}, config)
        resumed.invoke({"messages": [HumanMessage(content="Turn 4")], "tool_artifacts": [a, b]}, config)
        resumed.invoke({"messages": [HumanMessage(content="Turn 5")], "tool_artifacts": [a, b, c]}, config)
        snapshot = resumed.get_state(config).values["durable_context_snapshot"]

    # The old chain stays intact; no replay is forced by the empty anchor.
    assert payloads[1]["previous_response_id"] == "resp_1"
    assert payloads[2]["previous_response_id"] == "resp_2"
    assert payloads[3]["previous_response_id"] == "resp_3"
    for index in (2, 3, 4):
        sent = json.dumps(payloads[index]["input"])
        assert ARTIFACT_RENDER_HEADING in sent
        assert ARTIFACT_RENDER_UPDATE_HEADING not in sent
    # The update adding B carries the full list, so A is still present.
    fourth = json.dumps(payloads[3]["input"])
    assert "art_00000001" in fourth and "art_00000002" in fourth
    assert "artifact_updates" not in snapshot


def test_responses_api_restores_chaining_after_compaction_recomputes_a_delta():
    """A recomputed delta replays once, then subsequent calls resume chaining (#9392)."""
    payloads = []

    a = _artifact("art_00000001", "a.txt")
    b = _artifact("art_00000002", "b.txt")
    c = _artifact("art_00000003", "c.txt")
    config = {"configurable": {"thread_id": "durable-delta-compaction-chain"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        agent = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        for turn, artifacts in enumerate(([a], [a, b], [a, b, c]), start=1):
            agent.invoke({"messages": [HumanMessage(content=f"Turn {turn}")], "summary_text": "Kept summary", "tool_artifacts": artifacts}, config)
        assert payloads[2]["previous_response_id"] == "resp_2"
        # Compaction drops the intermediate AB update; the surviving update now
        # projects to +B and +C instead of the +C it originally carried.
        ab_update = next(
            message for message in agent.get_state(config).values["messages"] if message.additional_kwargs.get("durable_context_data") and "`art_00000002`" in str(message.content) and "`art_00000003`" not in str(message.content)
        )
        agent.update_state(config, {"messages": [RemoveMessage(id=ab_update.id)]})
        agent.invoke({"messages": [HumanMessage(content="Turn 4")], "summary_text": "Kept summary", "tool_artifacts": [a, b, c]}, config)
        agent.invoke({"messages": [HumanMessage(content="Turn 5")], "summary_text": "Kept summary", "tool_artifacts": [a, b, c]}, config)

    # The changed projection replays once in full...
    replay = payloads[3]
    assert "previous_response_id" not in replay
    replayed = json.dumps(replay["input"])
    assert ARTIFACT_RENDER_UPDATE_HEADING in replayed
    assert "art_00000002" in replayed and "art_00000003" in replayed
    # ...and the next unchanged call resumes chaining from the replay response.
    continued = payloads[4]
    assert continued["previous_response_id"] == "resp_4"
    assert "art_00000002" not in json.dumps(continued["input"])


def test_responses_api_preserves_legacy_checkpoint_protocol_and_chain():
    """A merge-base checkpoint keeps its full-list protocol and response chain (#9392)."""
    payloads = []

    a = _artifact("art_00000001", "a.txt")
    b = _artifact("art_00000002", "b.txt")
    c = _artifact("art_00000003", "c.txt")
    config = {"configurable": {"thread_id": "durable-legacy-checkpoint-chain"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        agent = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        agent.invoke({"messages": [HumanMessage(content="Turn 1")], "summary_text": "Kept summary", "tool_artifacts": [a]}, config)
        agent.invoke({"messages": [HumanMessage(content="Turn 2")], "summary_text": "Kept summary", "tool_artifacts": [a, b]}, config)
        # Downgrade to the merge-base checkpoint shape: no protocol pin on the
        # snapshot and no wire digest on the stored update.
        state = agent.get_state(config).values
        legacy_snapshot = {key: value for key, value in state["durable_context_snapshot"].items() if key != "artifact_updates"}
        stripped = [
            message.model_copy(update={"additional_kwargs": {key: value for key, value in message.additional_kwargs.items() if key != "durable_context_wire_digest"}})
            for message in state["messages"]
            if message.additional_kwargs.get("durable_context_data")
        ]
        assert stripped and all("durable_context_wire_digest" not in message.additional_kwargs for message in stripped)
        agent.update_state(config, {"durable_context_snapshot": legacy_snapshot, "messages": stripped})
        agent.invoke({"messages": [HumanMessage(content="Turn 3")], "summary_text": "Kept summary", "tool_artifacts": [a, b, c]}, config)
        agent.invoke({"messages": [HumanMessage(content="Turn 4")], "summary_text": "Kept summary", "tool_artifacts": [a, b, c]}, config)

    # The pre-upgrade checkpoint keeps chaining and its original full-list format.
    assert payloads[1]["previous_response_id"] == "resp_1"
    assert payloads[2]["previous_response_id"] == "resp_2"
    third = json.dumps(payloads[2]["input"])
    assert ARTIFACT_RENDER_HEADING in third and ARTIFACT_RENDER_UPDATE_HEADING not in third
    assert "art_00000001" in third and "art_00000002" in third and "art_00000003" in third
    assert payloads[3]["previous_response_id"] == "resp_3"
    assert "artifact_updates" not in agent.get_state(config).values["durable_context_snapshot"]


def test_responses_api_does_not_send_deltas_when_snapshot_started_without_artifact_contract():
    """A snapshot created while injection was off stays on the full-list protocol (#9392)."""
    payloads = []

    a = _artifact("art_00000001", "a.txt")
    b = _artifact("art_00000002", "b.txt")
    config = {"configurable": {"thread_id": "durable-delta-injection-late"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        off = create_agent(model, tools=[write_file], middleware=[DurableContextMiddleware(inject_tool_artifacts=False)], state_schema=ThreadState, checkpointer=saver)
        off.invoke({"messages": [HumanMessage(content="Turn 1")], "summary_text": "Kept summary"}, config)
        on = create_agent(model, tools=[write_file], middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        on.invoke({"messages": [HumanMessage(content="Turn 2")], "summary_text": "Kept summary", "tool_artifacts": [a]}, config)
        on.invoke({"messages": [HumanMessage(content="Turn 3")], "summary_text": "Kept summary", "tool_artifacts": [a, b]}, config)
        snapshot = on.get_state(config).values["durable_context_snapshot"]

    assert "previous_response_id" not in payloads[0]
    assert "Artifact handle changes" not in json.dumps(payloads[0]["input"])
    assert payloads[1]["previous_response_id"] == "resp_1"
    assert payloads[2]["previous_response_id"] == "resp_2"
    for payload in payloads[1:]:
        sent = json.dumps(payload["input"])
        assert ARTIFACT_RENDER_HEADING in sent
        assert ARTIFACT_RENDER_UPDATE_HEADING not in sent
    assert "artifact_updates" not in snapshot


@pytest.mark.parametrize("turn3_returns_response_id", [False, True], ids=["plain-reply", "responses-api"])
def test_responses_api_replay_without_response_id_does_not_resume_old_chain(turn3_returns_response_id):
    """A replay reply without a usable resp_ id must not let older ids chain (#9392)."""
    payloads = []

    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    a = _artifact("art_00000001", "a.txt")
    b = _artifact("art_00000002", "beta.person@example.test.txt")
    c = _artifact("art_00000003", "c.txt")
    masked = redact_text(b["display_name"], policy)
    assert masked != b["display_name"]
    config = {"configurable": {"thread_id": f"durable-redaction-replay-{turn3_returns_response_id}"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        original = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        original.invoke({"messages": [HumanMessage(content="Turn 1")], "tool_artifacts": [a]}, config)
        original.invoke({"messages": [HumanMessage(content="Turn 2")], "tool_artifacts": [a, b]}, config)
        assert payloads[1]["previous_response_id"] == "resp_1"
        assert "beta.person@example.test" in json.dumps(payloads[1]["input"])

        plain = None
        turn3_model = model
        if not turn3_returns_response_id:
            plain = RecordingModel(responses=[AIMessage(content="plain reply")])
            turn3_model = plain
        redacting = create_agent(turn3_model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True, pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
        redacting.invoke({"messages": [HumanMessage(content="Turn 3")], "tool_artifacts": [a, b, c]}, config)
        if plain is not None:
            visible = "\n".join(str(message.content) for message in plain.received[-1])
            assert "beta.person@example.test" not in visible
            assert masked in visible

        redacting_responses = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True, pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
        redacting_responses.invoke({"messages": [HumanMessage(content="Turn 4")], "tool_artifacts": [a, b, c]}, config)
        redacting_responses.invoke({"messages": [HumanMessage(content="Turn 5")], "tool_artifacts": [a, b, c]}, config)

    if not turn3_returns_response_id:
        # Turn 3 used a plain model, so the third HTTP payload is turn 4.
        assert "previous_response_id" not in payloads[2]
        sent = json.dumps(payloads[2]["input"])
        assert "beta.person@example.test" not in sent
        assert masked in sent
        assert payloads[3]["previous_response_id"] == "resp_3"
    else:
        assert "previous_response_id" not in payloads[2]
        sent = json.dumps(payloads[2]["input"])
        assert "beta.person@example.test" not in sent
        assert masked in sent
        assert payloads[3]["previous_response_id"] == "resp_3"
        assert "beta.person@example.test" not in json.dumps(payloads[3]["input"])


def test_responses_api_interrupted_replay_does_not_resume_old_chain():
    """A truncated replay reply has no usable id once the length guard runs (#9392)."""
    payloads = []
    replay_requests = []

    def replay_respond(request):
        replay_requests.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_truncated_responses_stream("resp_3"))

    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    a = _artifact("art_00000001", "a.txt")
    b = _artifact("art_00000002", "beta.person@example.test.txt")
    c = _artifact("art_00000003", "c.txt")
    masked = redact_text(b["display_name"], policy)
    config = {"configurable": {"thread_id": "durable-interrupted-replay"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        original = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        original.invoke({"messages": [HumanMessage(content="Turn 1")], "tool_artifacts": [a]}, config)
        original.invoke({"messages": [HumanMessage(content="Turn 2")], "tool_artifacts": [a, b]}, config)
        assert payloads[1]["previous_response_id"] == "resp_1"
        with httpx.Client(transport=httpx.MockTransport(replay_respond), trust_env=False) as trunc_client:
            stream_model = GuardedChatOpenAI(model="gpt-4.1", api_key="test-key", base_url="https://provider.invalid/v1", max_retries=0, streaming=True, use_responses_api=True, use_previous_response_id=True, http_client=trunc_client)
            interrupted = create_agent(
                stream_model,
                tools=[],
                middleware=[DurableContextMiddleware(inject_tool_artifacts=True, pii_redaction_config=policy), ModelLengthFinishReasonMiddleware()],
                state_schema=ThreadState,
                checkpointer=saver,
            )
            interrupted.invoke({"messages": [HumanMessage(content="Turn 3")], "tool_artifacts": [a, b, c]}, config)
        last_reply = next(message for message in reversed(interrupted.get_state(config).values["messages"]) if isinstance(message, AIMessage))
        continued = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True, pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
        continued.invoke({"messages": [HumanMessage(content="Turn 4")], "tool_artifacts": [a, b, c]}, config)
        continued.invoke({"messages": [HumanMessage(content="Turn 5")], "tool_artifacts": [a, b, c]}, config)

    # The interrupted replay reply's id is removed by the length guard, so the
    # next request must replay the corrected history instead of chaining to resp_2.
    assert "id" not in (last_reply.response_metadata or {})
    replay = replay_requests[0]
    assert "previous_response_id" not in replay
    sent = json.dumps(replay["input"])
    assert "beta.person@example.test" not in sent
    assert masked in sent
    assert "previous_response_id" not in payloads[2]
    corrected = json.dumps(payloads[2]["input"])
    assert "beta.person@example.test" not in corrected
    assert masked in corrected
    assert payloads[3]["previous_response_id"] == "resp_3"


def test_responses_api_replays_masked_history_after_redaction_restore():
    """Restoring raw text must refresh the wire digest so masked history replays (#9392)."""
    payloads = []
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    email = "beta.person@example.test"
    masked_email = redact_text(email, policy)
    assert masked_email != email
    config = {"configurable": {"thread_id": "durable-redaction-restore"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads), trust_env=False) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        plain = create_agent(model, middleware=[DurableContextMiddleware()], state_schema=ThreadState, checkpointer=saver)
        plain.invoke({"messages": [HumanMessage(content="Turn 1")], "summary_text": "clean summary"}, config)
        plain.invoke({"messages": [HumanMessage(content="Turn 2")], "summary_text": f"contact {email}"}, config)
        assert "previous_response_id" not in payloads[0]
        assert payloads[1]["previous_response_id"] == "resp_1"
        assert email in json.dumps(payloads[1]["input"])

        redacting = create_agent(model, middleware=[DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
        redacting.invoke({"messages": [HumanMessage(content="Turn 3")], "summary_text": "clean summary again"}, config)
        replay = payloads[2]
        assert "previous_response_id" not in replay
        replay_text = json.dumps(replay["input"])
        assert email not in replay_text
        assert masked_email in replay_text

        # Disable redaction and chaining for one turn: the provider now stores the
        # unmasked history under resp_4, so the persisted digest must follow it.
        unchained = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=False)
        plain_unchained = create_agent(unchained, middleware=[DurableContextMiddleware()], state_schema=ThreadState, checkpointer=saver)
        plain_unchained.invoke({"messages": [HumanMessage(content="Turn 4")], "summary_text": "clean summary again"}, config)
        assert "previous_response_id" not in payloads[3]
        assert email in json.dumps(payloads[3]["input"])

        # Re-enable redaction and chaining: turn 5 must replay the masked history
        # instead of chaining to resp_4, which holds the unmasked summary.
        redacting_again = create_agent(model, middleware=[DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
        redacting_again.invoke({"messages": [HumanMessage(content="Turn 5")], "summary_text": "clean summary again"}, config)

    final = payloads[4]
    assert "previous_response_id" not in final
    final_text = json.dumps(final["input"])
    assert email not in final_text
    assert masked_email in final_text


def test_responses_api_preserves_delta_contract_across_injection_toggle():
    """A pinned by_handle_v1 snapshot keeps the delta contract while injection is off (#9392)."""
    payloads = []
    a = _artifact("art_00000001", "a.txt")
    b = _artifact("art_00000002", "b.txt")
    config = {"configurable": {"thread_id": "durable-injection-toggle"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads), trust_env=False) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        enabled = create_agent(model, tools=[write_file], middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        disabled = create_agent(model, tools=[write_file], middleware=[DurableContextMiddleware(inject_tool_artifacts=False)], state_schema=ThreadState, checkpointer=saver)
        enabled.invoke({"messages": [HumanMessage(content="Turn 1")], "tool_artifacts": [a]}, config)
        disabled.invoke({"messages": [HumanMessage(content="Turn 2")], "tool_artifacts": [a]}, config)
        enabled.invoke({"messages": [HumanMessage(content="Turn 3")], "tool_artifacts": [a]}, config)
        enabled.invoke({"messages": [HumanMessage(content="Turn 4")], "tool_artifacts": [a, b]}, config)
        snapshot = enabled.get_state(config).values["durable_context_snapshot"]

    rule = '"Artifact handle changes" adds or replaces only the listed handles.'
    assert snapshot.get("artifact_updates") == "by_handle_v1"
    assert rule in next(item["content"] for item in payloads[0]["input"] if item.get("role") == "system")
    # Turning injection off replays, but the pinned snapshot keeps the delta contract.
    off_replay = payloads[1]
    assert "previous_response_id" not in off_replay
    assert "art_00000001" not in json.dumps(off_replay["input"])
    assert rule in next(item["content"] for item in off_replay["input"] if item.get("role") == "system")
    # Re-enabling sends A, then adding B sends the delta under the rule-bearing chain.
    assert payloads[2]["previous_response_id"] == "resp_2"
    assert "art_00000001" in json.dumps(payloads[2]["input"])
    delta = payloads[3]
    delta_text = json.dumps(delta["input"])
    assert ARTIFACT_RENDER_UPDATE_HEADING in delta_text
    assert "art_00000002" in delta_text and "art_00000001" not in delta_text
    for payload in payloads[2:]:
        systems = [item["content"] for item in payload["input"] if item.get("role") == "system"]
        assert all(rule in content for content in systems)


def test_responses_api_keeps_chaining_across_successive_artifact_updates():
    payloads = []

    handles = [f"art_0000000{i}" for i in range(1, 5)]
    names = ["a.txt", "b.txt", "c.txt", "d.txt"]
    config = {"configurable": {"thread_id": "durable-artifact-chain"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        agent = create_agent(model, middleware=[DurableContextMiddleware(inject_tool_artifacts=True)], state_schema=ThreadState, checkpointer=saver)
        entries = []
        for turn, (handle, name) in enumerate(zip(handles, names, strict=True), start=1):
            entries.append(_artifact(handle, name, mime_type="text/plain"))
            agent.invoke({"messages": [HumanMessage(content=f"Turn {turn}")], "tool_artifacts": list(entries)}, config)

    # Every continuation chains to the prior response instead of replaying the full
    # history: reprojecting a stored full-list update into its delta is a stable
    # rewrite the provider already holds, so it must not clear the response chain.
    assert len(payloads) == len(handles)
    for index in range(1, len(payloads)):
        assert payloads[index]["previous_response_id"] == f"resp_{index}", index
    # Each turn sends only the newly added handle; earlier handles stay in the chain.
    for index in range(1, len(payloads)):
        sent = json.dumps(payloads[index]["input"])
        assert handles[index] in sent
        assert handles[index - 1] not in sent


def test_responses_api_replays_when_a_policy_change_alters_a_stored_delta():
    payloads = []

    a = _artifact("art_00000001", "a.txt")
    b = _artifact("art_00000002", "beta.person@example.test.txt")
    c = _artifact("art_00000003", "c.txt")
    policy = PiiRedactionConfig(enabled=True, token_secret="synthetic-redaction-test-key")
    config = {"configurable": {"thread_id": "durable-artifact-policy-chain"}}
    saver = InMemorySaver()
    with httpx.Client(transport=_responses_transport(payloads)) as client:
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", http_client=client, use_responses_api=True, use_previous_response_id=True)
        before = create_agent(model, middleware=[DurableContextMiddleware()], state_schema=ThreadState, checkpointer=saver)
        before.invoke({"messages": [HumanMessage(content="Turn 1")], "tool_artifacts": [a]}, config)
        before.invoke({"messages": [HumanMessage(content="Turn 2")], "tool_artifacts": [a, b]}, config)
        after = create_agent(model, middleware=[DurableContextMiddleware(pii_redaction_config=policy)], state_schema=ThreadState, checkpointer=saver)
        after.invoke({"messages": [HumanMessage(content="Turn 3")], "tool_artifacts": [a, b, c]}, config)

    # The unchanged policy never broke the chain before the change...
    assert payloads[1]["previous_response_id"] == "resp_1"
    # ...but the resumed call repaints a stored delta under the new policy, so the
    # stored bytes no longer match the provider's copy and the chain must drop.
    replay = payloads[2]
    assert "previous_response_id" not in replay
    sent = json.dumps(replay["input"])
    assert "beta.person@example.test" not in sent
    assert redact_text(b["display_name"], policy) in sent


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
