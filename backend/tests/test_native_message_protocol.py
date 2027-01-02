"""Native message snapshots and the lossless LangChain adapter."""

import subprocess
import sys
from collections import OrderedDict, defaultdict, namedtuple
from copy import deepcopy
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType

import pytest
from hypothesis import given
from hypothesis import strategies as st
from langchain_core import messages as lc
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from deerflow.models import protocol as native
from deerflow.models.protocol.langchain_codec import from_langchain_message, from_langchain_messages, to_langchain_message, to_langchain_messages


def test_protocol_imports_without_provider_dependencies():
    # Even the parent packages must work without site-packages.
    harness = Path(__file__).resolve().parents[1] / "packages" / "harness"
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            """
import sys
sys.path.insert(0, sys.argv[1])
import deerflow.models.protocol.messages
import deerflow.models.protocol.events
loaded = [name for name in sys.modules if name.startswith(("langchain", "langgraph", "pydantic"))]
assert not loaded, loaded
""",
            str(harness),
        ],
        check=True,
    )


def test_factory_export_keeps_its_identity():
    from deerflow.models import create_chat_model
    from deerflow.models.factory import create_chat_model as factory

    assert create_chat_model is factory


def _round_trip(message: lc.BaseMessage):
    before = deepcopy(message)
    snapshot = from_langchain_message(message)
    expected = deepcopy(snapshot)
    restored = to_langchain_message(snapshot)
    assert type(restored) is type(message)
    assert restored == before
    assert dict(restored) == dict(before)
    assert from_langchain_message(restored) == expected
    assert message == before
    assert snapshot == expected

    restored.additional_kwargs["new"] = {}
    restored.response_metadata["new"] = []
    if isinstance(restored.content, list):
        restored.content.append("later")
    assert message == before
    assert snapshot == expected
    return snapshot


def test_openai_chat_keeps_raw_calls_and_normalized_calls_independent():
    raw = {"type": "function", "id": "old", "function": {"name": "web_fetch", "arguments": '{"url":"https://example.com"}'}}
    message = lc.AIMessage(
        content="",
        id="msg-1",
        name="planner",
        additional_kwargs={"tool_calls": [raw]},
        response_metadata={"finish_reason": "tool_calls", "model_name": "gpt-5.4", "token_usage": {"prompt_tokens": 16}},
    )
    # Middleware can clear parsed calls or enrich them after initial validation.
    assert not _round_trip(message.model_copy(update={"tool_calls": []})).tool_calls
    calls = [
        {"type": "tool_call", "name": "lookup", "id": None, "args": {"regions": ["US"]}, "extras": {"source": ["a"]}, "index": 0},
        {"name": "lookup", "id": "", "args": {}},
        {"type": "tool_call", "name": "lookup", "args": {}},
    ]
    invalid = [{"id": "bad", "type": "invalid_tool_call", "name": "lookup", "args": "{", "error": "Invalid JSON", "vendor": [1]}]
    usage = {
        "input_tokens": 16,
        "output_tokens": 4,
        "total_tokens": 20,
        "input_token_details": {"cache_read": 9, "cache_creation": 3, "audio": 1},
        "output_token_details": {"reasoning": 2, "vendor": {"bucket": 1}},
        "service_tier": "priority",
    }
    message = message.model_copy(update={"tool_calls": calls, "invalid_tool_calls": invalid, "usage_metadata": usage, "vendor": {"ids": [2]}})
    snapshot = _round_trip(message)
    assert [call.id for call in snapshot.tool_calls] == [None, "", None]
    assert snapshot.tool_calls[0].extras == {"index": 0, "extras": {"source": ["a"]}}
    assert snapshot.invalid_tool_calls[0].error == "Invalid JSON"
    assert snapshot.usage_metadata.input_token_details["cache_read"] == 9
    assert snapshot.usage_metadata.extras == {"service_tier": "priority"}

    restored = to_langchain_message(snapshot)
    restored.tool_calls[0]["args"]["regions"].clear()
    restored.tool_calls[0]["extras"]["source"].clear()
    restored.invalid_tool_calls[0]["vendor"].clear()
    restored.usage_metadata["output_token_details"]["vendor"].clear()
    restored.additional_kwargs["tool_calls"][0]["function"].clear()
    restored.response_metadata["token_usage"].clear()
    restored.vendor["ids"].clear()
    assert snapshot == from_langchain_message(message)
    assert to_langchain_message(snapshot) == message
    assert message.tool_calls[0]["args"]["regions"] == ["US"]


def test_openai_responses_mixed_content_and_opaque_items():
    message = lc.AIMessage(
        content=[
            "prefix",
            {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "Check"}], "encrypted_content": "opaque=="},
            {"type": "output_text", "text": "Report", "annotations": [{"type": "file_citation", "file_id": "f1"}]},
            {"type": "refusal", "refusal": "Cannot continue"},
            {"type": "non_standard", "value": {"refusal": "also visible"}, "extras": {"nested": [1]}},
            {"type": ["future"], "vendor": False},
            {"type": "text", "vendor": True},
            {},
            "",
        ],
        response_metadata={"id": "resp_1", "output_version": "v1", "model_provider": "openai"},
    )
    blocks = _round_trip(message).content
    assert blocks[0] == "prefix"
    assert isinstance(blocks[1], native.ReasoningBlock)
    assert blocks[1].encrypted_content == "opaque=="
    assert isinstance(blocks[2], native.TextBlock)
    assert isinstance(blocks[3], native.RefusalBlock)
    assert all(isinstance(block, native.RawContentBlock) for block in blocks[4:8])


def test_claude_thinking_and_documents_keep_signatures_and_cache_breakpoints():
    message = lc.AIMessage(
        content=[
            {"type": "thinking", "thinking": "Check the report before answering.", "signature": "test-signature"},
            {"type": "redacted_thinking", "data": "test-redacted-data"},
            {"type": "text", "text": "Report", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"file": "report.pdf"}},
        ],
        response_metadata={"stop_reason": "tool_use", "model": "claude", "stop_sequence": None},
    )
    snapshot = _round_trip(message)
    thinking, redacted, text, tool = snapshot.content
    assert thinking == native.ThinkingBlock("Check the report before answering.", signature="test-signature")
    assert redacted == native.RedactedThinkingBlock("test-redacted-data")
    assert isinstance(tool, native.RawContentBlock)
    restored = to_langchain_message(snapshot)
    restored.content[2]["cache_control"]["ttl"] = "5m"
    restored.content[3]["input"].clear()
    assert text.extras["cache_control"]["ttl"] == "1h"
    assert tool.data["input"]["file"] == "report.pdf"
    assert message.content[2]["cache_control"]["ttl"] == "1h"
    message.content[3]["input"].clear()
    assert tool.data["input"]["file"] == "report.pdf"

    human = lc.HumanMessage(
        content=[
            {"type": "document", "title": "report.pdf", "source": {"type": "base64", "data": "JVBERg==", "media_type": "application/pdf"}, "cache_control": {"type": "ephemeral"}},
            {"type": "document", "title": "Q4", "source": {"type": "text", "media_type": "text/plain", "data": "Quarterly notes"}},
            {"type": "image", "source": {"type": "url", "url": "https://example.com/chart.png"}},
        ]
    )
    pdf, notes, image = _round_trip(human).content
    assert (pdf.filename, pdf.mime_type, pdf.base64) == ("report.pdf", "application/pdf", "JVBERg==")
    assert notes.base64 is None
    assert image.url == "https://example.com/chart.png"


def test_gemini_and_openai_gateway_signatures_keep_original_call_ids():
    call_id = "  call-0\t雪 "
    signature = "c2lnMQ=="
    extra_content = {"google": {"thought_signature": signature, "tag": "keep"}}
    message = lc.AIMessage(
        content=[
            {"type": "thinking", "thinking": "Compare", "signature": signature},
            {"type": "reasoning", "reasoning": "Compare", "extras": {"signature": signature}},
            {"type": "text", "text": "Compare", "thought": True, "thought_signature": signature},
            {"type": "text", "text": "", "extras": {"signature": signature}},
        ],
        tool_calls=[{"id": call_id, "name": "lookup", "args": {"key": "first-a"}}],
        additional_kwargs={
            "__gemini_function_call_thought_signatures__": {call_id: signature},
            "__deerflow_openai_tool_signatures__": [{"slot": 0, "id": call_id, "extra_content": extra_content}],
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "lookup", "arguments": "{}"}, "extra_content": extra_content}],
        },
        response_metadata={"thought_signature": signature, "finish_reason": "STOP"},
    )
    snapshot = _round_trip(message)
    result = _round_trip(lc.ToolMessage(content="VAL:first-a", tool_call_id=call_id))
    assert snapshot.tool_calls[0].id == result.tool_call_id == call_id
    assert snapshot.content[2].reasoning == "Compare"
    assert snapshot.content[3].extras["extras"]["signature"] == signature


@pytest.mark.parametrize(
    ("model", "kwargs"),
    [
        ("deepseek", {"reasoning_content": "Check the inputs."}),
        ("minimax", {"reasoning_details": [{"type": "reasoning.text", "text": "structured"}], "reasoning_content": "structured"}),
        ("stepfun", {"reasoning": "plan", "reasoning_content": "plan"}),
        ("mimo", {"reasoning_content": ""}),
        ("vllm", {"reasoning": [{"type": "text", "text": "plan"}], "reasoning_content": "plan"}),
    ],
)
def test_reasoning_replay(model, kwargs):
    message = lc.AIMessage(content="answer", additional_kwargs=kwargs, response_metadata={"model_name": model})
    assert _round_trip(message).additional_kwargs == kwargs


def test_codex_completed_refusal_with_null_usage(monkeypatch):
    from deerflow.models import openai_codex_provider as codex

    monkeypatch.setattr(codex, "load_codex_cli_credential", lambda: codex.CodexCliCredential(access_token="test", account_id="test"))
    response = {
        "output": [
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Check"}]},
            {"type": "message", "content": [{"type": "refusal", "refusal": "Cannot "}, {"type": "refusal", "refusal": "continue."}]},
            {"type": "function_call", "call_id": "bad", "name": "lookup", "arguments": "[]"},
        ],
        "usage": None,
    }
    snapshot = _round_trip(codex.CodexChatModel()._parse_response(response).generations[0].message)
    assert snapshot.usage_metadata is None
    assert snapshot.content == snapshot.additional_kwargs["refusal"] == "Cannot continue."
    assert snapshot.additional_kwargs["reasoning_content"] == "Check"
    assert snapshot.response_metadata["finish_reason"] == "refusal"
    assert snapshot.invalid_tool_calls[0].args == "[]"


def test_streaming_chunks_preserve_independent_parsed_and_partial_calls():
    chunk = lc.AIMessageChunk(content="", tool_call_chunks=[{"id": "abc", "name": "lookup", "args": '{"n":', "index": 2}])
    chunk = chunk.model_copy(update={"tool_calls": [], "tool_call_chunks": [{**chunk.tool_call_chunks[0], "extra_content": {"google": {"thought_signature": "sig"}}}]})
    snapshot = _round_trip(chunk)
    assert snapshot.is_chunk and not snapshot.tool_calls
    assert snapshot.tool_call_chunks[0]["args"] == '{"n":'
    # MindIE's simulated stream carries numeric arguments and usage on the final chunk.
    terminal = lc.AIMessageChunk(
        content="",
        tool_calls=[{"id": "call_1", "name": "lookup", "args": {"x": 1, "ratios": [0.25]}}],
        usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        chunk_position="last",
    )
    assert _round_trip(terminal).chunk_position == "last"


@pytest.mark.parametrize("status", ["success", "error"])
def test_deerflow_artifact_and_human_input_history(status):
    from deerflow.agents.human_input import read_human_input_response
    from deerflow.agents.thread_state import merge_message_writes

    response = {"version": 1, "kind": "human_input_response", "source": "clarification", "request_id": "ask-1", "response_kind": "option", "option_id": "pdf", "value": "PDF"}
    artifact = {
        "structured_content": {"files": ["/mnt/user-data/outputs/a.txt"], "task_ids": ["x"]},
        "resource_links": [{"name": "quarterly report", "uri": "https://example.com/report.pdf", "mime_type": "application/pdf"}],
        "image_resource_names": {"https://example.com/plot.png": "Plot"},
    }
    history = [
        lc.SystemMessage(content="instructions", id="sys"),
        lc.HumanMessage(content="PDF", id="human", additional_kwargs={"human_input_response": response, "run_input_id": "in-1"}),
        lc.ToolMessage(
            content=["done", {"type": "file", "source": {"type": "url", "url": "/mnt/user-data/outputs/a.txt", "mime_type": "text/plain"}}],
            tool_call_id="call-1",
            name="mcp_report_gen",
            id="tool",
            status=status,
            artifact=artifact,
            additional_kwargs={"deerflow_tool_output_blob": {"version": 1, "ref": {"sha256": "0" * 64}, "encoding": "utf-8"}},
        ),
        lc.RemoveMessage(id="sys"),
        lc.RemoveMessage(id=REMOVE_ALL_MESSAGES),
    ]
    snapshots = from_langchain_messages(iter(history))
    assert snapshots == [_round_trip(message) for message in history]
    assert snapshots[2].status == status
    assert snapshots[2].content[1].url == "/mnt/user-data/outputs/a.txt"
    assert all(isinstance(message, native.RemoveMessage) for message in snapshots[-2:])
    restored = to_langchain_messages(iter(snapshots))
    assert restored == history
    assert read_human_input_response(restored[1].additional_kwargs) == response
    assert merge_message_writes(restored[:3], [restored[3]]) == restored[1:3]
    assert merge_message_writes(restored[:3], [restored[4]]) == []
    restored[1].additional_kwargs["human_input_response"].clear()
    restored[2].artifact["resource_links"][0].clear()
    restored[2].artifact["structured_content"]["files"].clear()
    assert snapshots[2].artifact == history[2].artifact == artifact
    assert snapshots[1].additional_kwargs["human_input_response"]["value"] == "PDF"
    assert history[1].additional_kwargs["human_input_response"]["value"] == "PDF"


@pytest.mark.parametrize(
    "message",
    [
        lc.HumanMessage(content=""),
        lc.HumanMessage(content=[]),
        lc.HumanMessageChunk(content=["", {"type": "text", "text": ""}]),
        lc.SystemMessageChunk(content="instruction", additional_kwargs={"__openai_role__": "developer"}),
        lc.ChatMessage(content="hello", role="critic"),
        lc.ChatMessageChunk(content="hello", role="critic"),
        lc.FunctionMessage(content="old", name="lookup", role="compat"),
        lc.FunctionMessageChunk(content="old", name="lookup"),
        lc.ToolMessageChunk(content=[], tool_call_id="", artifact=[{"path": "doc"}]),
        lc.BaseMessage(type="chat", content="plain base", role="critic"),
        lc.BaseMessage(type="function", content="missing name"),
        lc.BaseMessage(type="vendor", content="message", role="critic", extras={"x": 1}),
        lc.BaseMessageChunk(type="vendor_chunk", content=["x"], vendor={"nested": []}),
    ],
)
def test_roles_chunks_and_content_shapes(message):
    snapshot = _round_trip(message)
    assert isinstance(snapshot.content, str) == isinstance(message.content, str)
    assert snapshot.is_chunk == isinstance(message, lc.BaseMessageChunk)


def test_multimodal_block_shapes():
    snapshot = _round_trip(
        lc.HumanMessage(
            content=[
                {"type": "input_text", "text": "Describe"},
                {"type": "image_url", "image_url": {"url": "https://example.com/plot.png", "detail": "high"}},
                {"type": "input_image", "image_url": "data:image/png;base64,QUJD"},
                {"type": "file", "file": {"filename": "plan.txt", "file_data": "QUJD"}},
                {"type": "input_audio", "input_audio": {"data": "QUJD", "format": "wav"}},
                {"type": "audio", "mime_type": "audio/mpeg", "base64": "QUJD"},
                {"type": "file", "url": None, "mime_type": "image/png", "filename": ""},
            ]
        )
    )
    _, url, inline, file, audio, mp3, legacy = snapshot.content
    assert url.url == "https://example.com/plot.png"
    assert inline.url == "data:image/png;base64,QUJD"
    assert file.filename == "plan.txt" and file.base64 == "QUJD"
    assert isinstance(audio, native.AudioBlock) and audio.base64 == "QUJD"
    assert mp3.mime_type == "audio/mpeg"
    assert legacy.url is None and legacy.filename == ""


def test_native_construction_and_events_own_their_payloads():
    data = {"x": [{"value": 1}]}
    call = native.ToolCall(None, "lookup", data)
    usage = native.UsageMetadata(1, 2, 3, input_token_details=data)
    message = native.AssistantMessage(
        content=(native.TextBlock("hi", extras=data), native.RawContentBlock(data)),
        tool_calls=(call,),
        usage_metadata=usage,
        additional_kwargs=data,
        response_metadata=data,
        extras={"vendor": data},
    )
    tool = native.ToolMessage(tool_call_id="", artifact=data)
    events: list[native.ModelEvent] = [
        native.TextDelta("hello"),
        native.ReasoningDelta("plan"),
        native.ToolCallStart(0, None, "lookup"),
        native.ToolCallDelta(0, "{"),
        native.ToolCallComplete(0, call),
        native.UsageEvent(usage),
        native.RefusalEvent("refused"),
        native.ResponseMetadataEvent(data),
        native.MessageComplete(message),
        native.StreamError("stopped"),
    ]
    expected = deepcopy(events)
    data["x"][0].clear()
    call.args["x"].clear()
    usage.input_token_details["x"].clear()
    assert events == expected
    assert tool.artifact == {"x": [{"value": 1}]}
    assert message == events[-2].message
    message.additional_kwargs["x"].clear()
    assert events == expected
    with pytest.raises(FrozenInstanceError):
        message.id = "other"
    with pytest.raises(ValueError, match="role.*type"):
        native.CustomMessage(content="missing-identity")

    # Nested read-only mappings (MappingProxyType) are normalized into owned dicts
    # while sibling container subclasses keep their types.
    inner = {"count": 1}
    sibling_dd = defaultdict(list, {"k": [1]})
    proxied = native.AssistantMessage(content="hi", additional_kwargs={"nested": MappingProxyType(inner), "dd": sibling_dd})
    inner["count"] = 2
    sibling_dd["k"].append(9)
    assert proxied.additional_kwargs["nested"] == {"count": 1}
    assert type(proxied.additional_kwargs["dd"]) is defaultdict
    assert proxied.additional_kwargs["dd"].default_factory is list
    assert proxied.additional_kwargs["dd"]["k"] == [1]

    # Frozenset members are deep-copied so caller mutations never leak into snapshots or events.
    class _MutableMember:
        def __init__(self, items: list[int]) -> None:
            self.items = items

    member = _MutableMember([1, 2])
    with_frozenset = native.AssistantMessage(content="hi", additional_kwargs={"members": frozenset([member])})
    completed = native.MessageComplete(with_frozenset)
    member.items.append(3)
    assert next(iter(with_frozenset.additional_kwargs["members"])).items == [1, 2]
    assert next(iter(completed.message.additional_kwargs["members"])).items == [1, 2]

    # Opaque tool artifacts preserve container subclasses across construction and codec round-trip.
    _ArtifactPair = namedtuple("_ArtifactPair", ["label", "entries"])
    dd_artifact = defaultdict(list, {"rows": [1]})
    od_artifact = OrderedDict([("second", [2]), ("first", [1])])
    nt_artifact = _ArtifactPair("summary", [3])
    subclass_tool = native.ToolMessage(tool_call_id="c1", artifact=(dd_artifact, od_artifact, nt_artifact))
    dd_artifact["rows"].append(99)
    od_artifact["second"].append(99)
    nt_artifact.entries.append(99)
    for checked in (subclass_tool, from_langchain_message(to_langchain_message(subclass_tool))):
        dd_out, od_out, nt_out = checked.artifact
        assert type(dd_out) is defaultdict and dd_out.default_factory is list and dd_out["rows"] == [1]
        assert type(od_out) is OrderedDict and list(od_out.keys()) == ["second", "first"] and od_out["second"] == [2]
        assert type(nt_out) is _ArtifactPair and nt_out.label == "summary" and nt_out.entries == [3]

    # Converted snapshots round-trip cleanly through LangGraph's checkpointer serializer.
    serde = JsonPlusSerializer()
    lc_msg = to_langchain_message(message)
    assert serde.loads_typed(serde.dumps_typed(lc_msg)) == lc_msg


_text = st.text(max_size=20)
_nullable_text = st.none() | _text
_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False) | _text,
    lambda child: st.lists(child, max_size=3) | st.dictionaries(_text, child, max_size=3),
    max_leaves=8,
)
_metadata = st.dictionaries(_text, _json, max_size=3)
_usage = st.fixed_dictionaries(
    {"input_tokens": st.integers(0, 10000), "output_tokens": st.integers(0, 10000), "total_tokens": st.integers(0, 20000)},
    optional={"input_token_details": _metadata, "output_token_details": _metadata, "vendor": _json},
)
_call = st.fixed_dictionaries({"name": _text, "id": _nullable_text, "args": _metadata, "type": st.just("tool_call")}, optional={"extras": _metadata, "index": st.integers(0, 5)})
_invalid = st.fixed_dictionaries({"name": _nullable_text, "id": _nullable_text, "args": _nullable_text, "error": _nullable_text, "type": st.just("invalid_tool_call")})
_block = st.one_of(
    _text,
    _metadata,
    st.fixed_dictionaries({"type": st.just("text"), "text": _text, "extras": _metadata}),
    st.fixed_dictionaries({"type": st.just("thinking"), "thinking": _text, "signature": _nullable_text}),
    st.fixed_dictionaries({"type": st.just("image"), "base64": _text, "mime_type": _text}),
    st.fixed_dictionaries({"type": st.just("vendor"), "data": _json, "cache_control": _metadata}),
)


@st.composite
def _langchain_messages(draw):
    cls = draw(st.sampled_from([lc.HumanMessage, lc.SystemMessage, lc.AIMessage, lc.AIMessageChunk, lc.ToolMessage, lc.ChatMessage, lc.RemoveMessage]))
    common = {
        "id": draw(_text),
        "name": draw(_nullable_text),
        "additional_kwargs": draw(_metadata),
        "response_metadata": draw(_metadata),
        "vendor": draw(_json),
    }
    if cls is lc.RemoveMessage:
        return cls(**common)
    common["content"] = draw(_text | st.lists(_block, max_size=5))
    if issubclass(cls, lc.AIMessage):
        # Include checkpoint data enriched after validation, like DeerFlow middleware.
        return cls(**common).model_copy(
            update={
                "tool_calls": draw(st.lists(_call, max_size=3)),
                "invalid_tool_calls": draw(st.lists(_invalid, max_size=2)),
                "usage_metadata": draw(st.none() | _usage),
            }
        )
    if cls is lc.ToolMessage:
        return cls(**common, tool_call_id=draw(_text), status=draw(st.sampled_from(["success", "error"])), artifact=draw(_json))
    if cls is lc.ChatMessage:
        return cls(**common, role=draw(_text))
    return cls(**common)


@given(_langchain_messages())
def test_generated_langchain_snapshots(message):
    _round_trip(message)


_native_block = st.one_of(
    _text,
    st.builds(native.TextBlock, _text),
    st.builds(native.ImageBlock, url=_text, mime_type=_text),
    st.builds(native.FileBlock, base64=_text, filename=_text, mime_type=_text),
    st.builds(native.AudioBlock, base64=_text, mime_type=_text),
    st.builds(native.ThinkingBlock, _text, signature=_nullable_text),
    st.builds(native.RedactedThinkingBlock, _text),
    st.builds(native.ReasoningBlock, reasoning=_nullable_text, encrypted_content=_nullable_text),
    st.builds(native.RefusalBlock, _text),
    st.builds(native.RawContentBlock, st.fixed_dictionaries({"type": st.just("unknown"), "payload": _json})),
)


@given(
    content=_text | st.lists(_native_block, max_size=5).map(tuple),
    calls=st.lists(st.builds(native.ToolCall, _nullable_text, _text, _metadata), max_size=2).map(tuple),
    invalid=st.lists(st.builds(native.InvalidToolCall, _nullable_text, _nullable_text, _nullable_text, _nullable_text), max_size=2).map(tuple),
    usage=st.none() | st.builds(native.UsageMetadata, st.integers(0, 1000), st.integers(0, 1000), st.integers(0, 2000), _metadata, _metadata),
    kwargs=_metadata,
    metadata=_metadata,
    artifact=_json,
)
def test_generated_native_history(content, calls, invalid, usage, kwargs, metadata, artifact):
    history = [
        native.SystemMessage(content=content),
        native.HumanMessage(content=content, additional_kwargs=kwargs),
        native.AssistantMessage(content=content, tool_calls=calls, invalid_tool_calls=invalid, usage_metadata=usage, additional_kwargs=kwargs, response_metadata=metadata),
        native.ToolMessage(content=content, tool_call_id="call", artifact=artifact),
        native.CustomMessage(content=content, role="critic"),
        native.RemoveMessage(id="removed"),
    ]
    before = deepcopy(history)
    converted = to_langchain_messages(history)
    assert from_langchain_messages(converted) == before
    assert history == before
