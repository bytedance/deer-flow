"""Effective tool scope of explicitly activated ``tool-policy: strict`` skills."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

# Host tools a strict skill keeps without listing them. They ask the user, track
# the plan or discover schemas, and have no business effect of their own.
# Removing them would strand a workflow: no clarification, a plan-mode todo list
# that cannot be completed, or a listed MCP tool that cannot be promoted.
STRICT_POLICY_HOST_TOOL_NAMES = frozenset({"ask_clarification", "tool_search", "write_todos"})


@dataclass(frozen=True, slots=True)
class StrictToolScope:
    """The allowlist the active strict skills put on one turn.

    A scope only narrows. A listed tool still has to be configured for the
    agent and pass authorization.
    """

    skill_names: tuple[str, ...]
    allowed_tools: frozenset[str]

    @classmethod
    def combine(cls, strict_tools_by_skill: Mapping[str, tuple[str, ...] | None]) -> StrictToolScope | None:
        """Union the strict allowlists; ``None`` when no active skill is strict.

        The user activated every skill in the mapping, so each strict workflow
        keeps the tools it needs. An advisory skill (``None``) adds nothing:
        activating it next to a strict one must not lift the restriction.
        """
        strict = {name: tools for name, tools in strict_tools_by_skill.items() if tools is not None}
        if not strict:
            return None
        return cls(tuple(strict), frozenset(tool for tools in strict.values() for tool in tools))

    def permits(self, tool_name: object) -> bool:
        return tool_name in self.allowed_tools or tool_name in STRICT_POLICY_HOST_TOOL_NAMES
