"""Tests for compact tool-activity formatting helpers (pure)."""

from deerflow.tui.message_format import (
    format_tool_detail,
    format_tool_result,
    summarize_tool_title,
    truncate,
)


def test_summarize_unknown_tool_falls_back_to_humanized_name():
    assert summarize_tool_title("my_custom_tool") == "My Custom Tool"


def test_format_tool_detail_unknown_args_compact_json():
    detail = format_tool_detail("mystery", {"a": 1, "b": 2})
    assert "a" in detail and "1" in detail


def test_format_tool_detail_empty_args_is_empty_string():
    assert format_tool_detail("bash", {}) == ""


def test_truncate_long_text_adds_marker():
    out = truncate("x" * 200, 50)
    assert len(out) <= 50 + 1  # marker char
    assert out.endswith("…")


def test_format_tool_result_handles_non_string():
    assert format_tool_result({"ok": True}) != ""
