"""Compaction input must preserve tool execution status separately from tool text."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, get_buffer_string

from deerflow.agents.middlewares.summarization_middleware import _DEERFLOW_SUMMARY_PROMPT, DeerFlowSummarizationMiddleware
from deerflow.agents.middlewares.tool_result_meta import APPROVED_ARGS_KEY, TOOL_META_KEY
from deerflow.config.pii_redaction_config import PiiRedactionConfig

_PATH = "/mnt/user-data/uploads/log.txt"
_DIAGNOSTIC = f"Error: File not found: {_PATH}"


def _middleware(pii_redaction: PiiRedactionConfig | None = None) -> DeerFlowSummarizationMiddleware:
    return DeerFlowSummarizationMiddleware(
        model=FakeListChatModel(responses=["unused"]),
        summary_prompt=_DEERFLOW_SUMMARY_PROMPT,
        app_config=SimpleNamespace(pii_redaction=pii_redaction),
    )


def _history(status: str) -> list:
    call = {"name": "read_file", "args": {"path": _PATH}, "id": "read-1"}
    result = ToolMessage(
        content=_DIAGNOSTIC,
        name="read_file",
        tool_call_id="read-1",
        status=status,
        additional_kwargs={TOOL_META_KEY: {"status": status, "source": "tool_return"}},
    )
    return [
        HumanMessage(content=f"Read {_PATH}."),
        AIMessage(content="", tool_calls=[call]),
        result,
        AIMessage(content="Read attempted."),
    ]


@pytest.mark.parametrize("status", ("error", "success"))
def test_summary_prompt_preserves_tool_status_for_identical_text(status: str):
    middleware = _middleware()

    prompt = middleware._build_summary_prompt(_history(status))

    assert prompt is not None
    assert _DIAGNOSTIC in prompt
    assert f'"status": "{status}"' in prompt
    assert '"source": "tool_return"' in prompt


def test_summary_prompt_distinguishes_failed_read_from_successful_diagnostic_read():
    middleware = _middleware()

    failed = middleware._build_summary_prompt(_history("error"))
    succeeded = middleware._build_summary_prompt(_history("success"))

    assert failed is not None and succeeded is not None
    assert failed != succeeded
    assert '"status": "error"' in failed
    assert '"status": "success"' in succeeded


def test_summary_projection_does_not_mutate_stored_messages():
    middleware = _middleware()
    messages = _history("error")
    stored = messages[2]
    original_kwargs = dict(stored.additional_kwargs)

    source = middleware._summary_source_text(messages)
    prompt = middleware._build_summary_prompt(messages)

    assert stored.content == _DIAGNOSTIC
    assert stored.additional_kwargs == original_kwargs
    assert isinstance(source, str) and _DIAGNOSTIC in source
    assert prompt is not None


def test_summary_projection_preserves_pii_redaction():
    redaction = PiiRedactionConfig(enabled=True, token_secret="summarization-tool-status-secret")
    middleware = _middleware(pii_redaction=redaction)
    call = {"name": "read_file", "args": {"path": _PATH}, "id": "read-1"}
    text = "Contact owner@example.com about the failed read."
    result = ToolMessage(
        content=text,
        name="read_file",
        tool_call_id="read-1",
        status="error",
        additional_kwargs={TOOL_META_KEY: {"status": "error", "source": "tool_return"}},
    )

    prompt = middleware._build_summary_prompt(
        [
            HumanMessage(content=f"Read {_PATH}."),
            AIMessage(content="", tool_calls=[call]),
            result,
        ]
    )

    assert prompt is not None
    assert "owner@example.com" not in prompt
    assert '"status": "error"' in prompt
    assert result.content == text


def test_summary_projection_keeps_unstamped_tool_results_unchanged():
    middleware = _middleware()
    result = ToolMessage(content="plain result", name="read_file", tool_call_id="read-1")

    source = middleware._summary_source_text([result])

    assert source == get_buffer_string([result])
    assert "deerflow_tool_meta" not in source


def test_summary_projection_keeps_approval_notice():
    middleware = _middleware()
    result = ToolMessage(
        content=_DIAGNOSTIC,
        name="read_file",
        tool_call_id="read-1",
        status="error",
        additional_kwargs={
            TOOL_META_KEY: {"status": "error", "source": "tool_return"},
            "deerflow_approval_edit": {"changes": [{"field": "path", "before": "old", "after": _PATH}], "omitted": False},
        },
    )

    source = middleware._summary_source_text([result])

    envelope = json.loads(source.split("Tool: ", 1)[1])
    assert envelope["deerflow_tool_meta"]["status"] == "error"
    assert envelope["content"] == _DIAGNOSTIC
    assert "Approved changes" in envelope["reviewer_edit"]


def _history_text_blocks(status: str, *, approval_edit: bool = False) -> list:
    call = {"name": "read_file", "args": {"path": _PATH}, "id": "read-1"}
    kwargs = {TOOL_META_KEY: {"status": status, "source": "tool_return"}}
    if approval_edit:
        kwargs["deerflow_approval_edit"] = {"changes": [{"field": "path", "before": "old", "after": _PATH}], "omitted": False}
    result = ToolMessage(
        content=[{"type": "text", "text": _DIAGNOSTIC}],
        name="read_file",
        tool_call_id="read-1",
        status=status,
        additional_kwargs=kwargs,
    )
    return [
        HumanMessage(content=f"Read {_PATH}."),
        AIMessage(content="", tool_calls=[call]),
        result,
        AIMessage(content="Read attempted."),
    ]


@pytest.mark.parametrize("status", ("error", "success"))
def test_summary_prompt_preserves_tool_status_for_text_block_lists(status: str):
    middleware = _middleware()

    prompt = middleware._build_summary_prompt(_history_text_blocks(status))

    assert prompt is not None
    assert _DIAGNOSTIC in prompt
    assert f'"status": "{status}"' in prompt
    assert '"source": "tool_return"' in prompt


def test_summary_prompt_distinguishes_text_block_statuses():
    middleware = _middleware()

    failed = middleware._build_summary_prompt(_history_text_blocks("error"))
    succeeded = middleware._build_summary_prompt(_history_text_blocks("success"))

    assert failed is not None and succeeded is not None
    assert failed != succeeded
    assert '"status": "error"' in failed
    assert '"status": "success"' in succeeded


def test_text_block_projection_keeps_approval_notice_and_status():
    middleware = _middleware()
    stored = _history_text_blocks("error", approval_edit=True)[2]
    original_content = list(stored.content)
    original_kwargs = dict(stored.additional_kwargs)

    source = middleware._summary_source_text([stored])

    envelope = json.loads(source.split("Tool: ", 1)[1])
    assert envelope["deerflow_tool_meta"]["status"] == "error"
    assert envelope["content"] == _DIAGNOSTIC
    assert "Approved changes" in envelope["reviewer_edit"]
    assert stored.content == original_content
    assert stored.additional_kwargs == original_kwargs


def test_text_block_projection_keeps_documents_on_existing_path():
    middleware = _middleware()
    result = ToolMessage(
        content=[{"type": "document", "title": "diag", "source": {"type": "text", "data": _DIAGNOSTIC}}],
        name="read_file",
        tool_call_id="read-1",
        status="error",
        additional_kwargs={TOOL_META_KEY: {"status": "error", "source": "tool_return"}},
    )

    source = middleware._summary_source_text([result])

    assert "Document:" in source
    assert _DIAGNOSTIC in source
    assert "deerflow_tool_meta" not in source


def test_text_block_projection_keeps_mixed_media_on_existing_path():
    middleware = _middleware()
    result = ToolMessage(
        content=[{"type": "text", "text": _DIAGNOSTIC}, {"type": "image", "url": "https://example.com/a.png"}],
        name="read_file",
        tool_call_id="read-1",
        status="error",
        additional_kwargs={TOOL_META_KEY: {"status": "error", "source": "tool_return"}},
    )

    source = middleware._summary_source_text([result])

    assert "deerflow_tool_meta" not in source
    assert source == get_buffer_string([result])


@pytest.mark.parametrize("blocks", [False, True], ids=["string", "text-blocks"])
def test_summary_projection_honors_current_approval_redaction_policy(blocks: bool):
    edited_value = "reviewer-secret-value-42"
    edit = {"changes": [{"field": "path", "before": "/old", "after": edited_value}], "omitted": False}
    result = ToolMessage(
        content=[{"type": "text", "text": _DIAGNOSTIC}] if blocks else _DIAGNOSTIC,
        name="read_file",
        tool_call_id="read-1",
        status="error",
        additional_kwargs={
            TOOL_META_KEY: {"status": "error", "source": "tool_return"},
            APPROVED_ARGS_KEY: edit,
        },
    )

    # Checkpoint saved before PII filtering was enabled.
    without_filtering = _middleware(PiiRedactionConfig(enabled=False))._summary_source_text([result])
    assert edited_value in without_filtering

    # Same stored checkpoint reopened after the setting changed.
    with_filtering = _middleware(PiiRedactionConfig(enabled=True, token_secret="summarization-tool-status-secret"))._summary_source_text([result])
    assert edited_value not in with_filtering
    assert "Some or all approved values are omitted." in with_filtering
    assert '"status": "error"' in with_filtering
    assert result.additional_kwargs[APPROVED_ARGS_KEY] == edit


@pytest.mark.parametrize(
    "content",
    [
        ["same text"],
        ["same ", {"type": "text", "text": "text"}],
    ],
    ids=["plain-string-list", "mixed-string-and-text-block"],
)
def test_summary_prompt_preserves_status_for_text_lists_with_plain_strings(content):
    middleware = _middleware()
    call = {"name": "read_file", "args": {"path": _PATH}, "id": "read-1"}

    def prompt(status: str) -> str | None:
        result = ToolMessage(
            content=list(content),
            name="read_file",
            tool_call_id="read-1",
            status=status,
            additional_kwargs={TOOL_META_KEY: {"status": status, "source": "tool_return"}},
        )
        return middleware._build_summary_prompt(
            [
                HumanMessage(content=f"Read {_PATH}."),
                AIMessage(content="", tool_calls=[call]),
                result,
            ]
        )

    failed = prompt("error")
    succeeded = prompt("success")

    assert failed is not None and succeeded is not None
    assert failed != succeeded
    assert '"status": "error"' in failed
    assert '"status": "success"' in succeeded
    assert "same text" in failed
    assert "same text" in succeeded
