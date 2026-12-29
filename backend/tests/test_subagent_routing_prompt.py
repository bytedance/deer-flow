"""Prompt-contract tests for benefit-based subagent routing."""

from deerflow.subagents.builtins.general_purpose import GENERAL_PURPOSE_CONFIG
from deerflow.tools.builtins.task_tool import task_tool


def test_general_purpose_and_task_descriptions_match_routing_policy() -> None:
    tool_description = task_tool.description
    role_description = GENERAL_PURPOSE_CONFIG.description

    assert "expected benefit" in tool_description
    assert "independent" in tool_description
    assert "Splitting dependent steps across parallel subagents" in tool_description
    assert "clear delegation benefit" in role_description
    assert "merely because it is sequential" in role_description
    assert "bounded dependent chain may still be delegated" in role_description
