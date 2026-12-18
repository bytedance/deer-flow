"""Regression tests for GuardedChatAnthropic root-level tool schema sanitization."""

from deerflow.models.claude_provider import _sanitize_anthropic_tool_list


def test_sanitize_anthropic_tool_list_strips_root_composition_keywords():
    original_schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "edits": {
                "type": "array",
                "items": {
                    "type": "object",
                    "oneOf": [{"required": ["old_str"]}, {"required": ["new_str"]}],
                },
            },
        },
        "required": ["path"],
        "additionalProperties": False,
        "oneOf": [{"required": ["old_str", "new_str"]}, {"required": ["edits"]}],
        "anyOf": [],
        "allOf": [],
        "not": {},
    }
    original_tool = {
        "name": "str_replace",
        "description": "Replace text",
        "input_schema": original_schema,
        "cache_control": {"type": "ephemeral"},
    }
    tools = [original_tool]

    cleaned = _sanitize_anthropic_tool_list(tools)

    assert cleaned is not tools
    assert cleaned[0] is not original_tool
    cleaned_schema = cleaned[0]["input_schema"]
    assert cleaned_schema is not original_schema
    for key in ("oneOf", "anyOf", "allOf", "not"):
        assert key not in cleaned_schema
        assert key in original_schema  # caller-owned dict untouched
    assert cleaned_schema["required"] == ["path"]
    assert cleaned_schema["additionalProperties"] is False
    # Nested property schemas remain intact
    assert "oneOf" in cleaned_schema["properties"]["edits"]["items"]
    assert cleaned[0]["cache_control"] == {"type": "ephemeral"}


def test_sanitize_anthropic_tool_list_returns_same_list_when_clean():
    tools = [{"name": "bash", "input_schema": {"type": "object", "properties": {"cmd": {"type": "string"}}}}]
    assert _sanitize_anthropic_tool_list(tools) is tools


def test_sanitize_anthropic_tool_list_handles_tuple_tools():
    tools = (
        {
            "name": "str_replace",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "oneOf": [{"required": ["old_str"]}, {"required": ["edits"]}],
            },
        },
    )
    cleaned = _sanitize_anthropic_tool_list(tools)
    assert isinstance(cleaned, list)
    assert "oneOf" not in cleaned[0]["input_schema"]
    assert "oneOf" in tools[0]["input_schema"]
