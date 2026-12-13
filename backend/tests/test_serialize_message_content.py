"""Keep tool output readable in the UI when messages carry structured blocks.

Regression for https://github.com/bytedance/deer-flow/issues/1149
"""

import pytest
from langchain_core.messages import ToolMessage

from deerflow.client import DeerFlowClient


@pytest.mark.parametrize(
    ("content", "name", "expected"),
    [
        pytest.param("ok", "search", "ok", id="string"),
        pytest.param([{"type": "text", "text": "hello world"}], "search", "hello world", id="text-block"),
        pytest.param(
            [{"type": "text", "text": "line 1"}, {"type": "text", "text": "line 2"}],
            "search",
            "line 1\nline 2",
            id="separate-text-blocks",
        ),
        pytest.param(['{"a"', ': "b"}'], "search", '{"a": "b"}', id="contiguous-json-chunks"),
        pytest.param(
            ["prefix", "-continued", {"type": "text", "text": "block text"}],
            "search",
            "prefix-continued\nblock text",
            id="chunks-then-block",
        ),
        pytest.param(
            [{"type": "text", "text": "found results"}, {"type": "image_url", "image_url": {"url": "http://img.png"}}],
            "view_image",
            "found results",
            id="skip-image",
        ),
        pytest.param([], "search", "", id="empty"),
        pytest.param(["plain text block"], "search", "plain text block", id="plain-string-in-list"),
        pytest.param(42, "calc", "42", id="number"),
    ],
)
def test_serialize_tool_content(content, name, expected):
    msg = ToolMessage(content=content, tool_call_id="tc1", name=name)
    result = DeerFlowClient._serialize_message(msg)
    assert result["type"] == "tool"
    assert result["content"] == expected


# Exercise raw inputs directly, before LangChain can coerce message content.
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param("hello", "hello", id="string"),
        pytest.param([{"type": "text", "text": "hi"}], "hi", id="text-block"),
        pytest.param(
            [{"type": "text", "text": "first"}, {"type": "thinking", "thinking": "skip"}, {"type": "text", "text": "second"}],
            "first\nsecond",
            id="skip-thinking-between-blocks",
        ),
        pytest.param(["a", "b"], "a\nb", id="separate-plain-strings"),
        pytest.param([], "", id="empty"),
        pytest.param(42, "42", id="number-42"),
        pytest.param(123, "123", id="number-123"),
    ],
)
def test_extract_text(content, expected):
    assert DeerFlowClient._extract_text(content) == expected
