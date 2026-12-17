"""Resolve delegation defaults before the shared model policy is applied."""

from dataclasses import dataclass
from typing import Any

from deerflow.models.reasoning import GENERIC_EFFORT_VALUES, resolve_reasoning_contract, resolve_reasoning_request
from deerflow.subagents.config import SubagentConfig


@dataclass(frozen=True)
class SubagentReasoningRequest:
    thinking_enabled: bool | None
    reasoning_effort: str | None


def resolve_subagent_reasoning(
    config: SubagentConfig,
    model_config: Any,
    *,
    parent_model_config: Any = None,
    parent_model_name: str | None = None,
    parent_thinking_enabled: bool | None = None,
    parent_reasoning_effort: str | None = None,
    parent_effort_aliases: dict[str, str] | None = None,
) -> SubagentReasoningRequest:
    """Explicit worker overrides win; otherwise inherit compatible effective settings.

    A missing parent preference (or ``reasoning_source: model``) leaves the
    model/provider default intact. Inherited preferences adapt to the child's
    capabilities; explicit requests still go through factory validation.
    """
    thinking = config.thinking_enabled
    effort = config.reasoning_effort
    if config.reasoning_source != "inherit":
        return SubagentReasoningRequest(thinking, effort)

    contract = resolve_reasoning_contract(model_config)
    if thinking is None and isinstance(parent_thinking_enabled, bool):
        thinking = parent_thinking_enabled
        if contract.thinking == "required":
            thinking = True
        elif contract.thinking == "unsupported":
            thinking = False

    target = contract.effort
    if effort is not None or target is None or not isinstance(parent_reasoning_effort, str):
        return SubagentReasoningRequest(thinking, effort)
    # A caller's off value must not override the child's enabled template.
    if thinking is True and parent_thinking_enabled is False and parent_reasoning_effort == "none":
        return SubagentReasoningRequest(thinking, None)

    # A queued request owns its submission-time aliases, including an empty map.
    # Only legacy callers need to consult the current parent profile.
    if parent_effort_aliases is None:
        parent = resolve_reasoning_contract(parent_model_config).effort
        if parent_model_config is not None and parent is None:
            return SubagentReasoningRequest(thinking, None)
        parent_name = getattr(parent_model_config, "name", None)
        alias_map = parent.aliases if parent else {}
    else:
        parent_name = parent_model_name
        alias_map = parent_effort_aliases

    inherited = parent_reasoning_effort
    same_legacy_profile = not target.strict and parent_name is not None and parent_name == getattr(model_config, "name", None)
    if inherited not in target.values and inherited not in target.aliases:
        # Only an unambiguous generic alias can bridge provider vocabularies.
        aliases = [key for key in GENERIC_EFFORT_VALUES if alias_map.get(key) == inherited]
        if len(aliases) == 1:
            inherited = aliases[0]
        if not same_legacy_profile and inherited not in target.values and inherited not in target.aliases:
            return SubagentReasoningRequest(thinking, None)

    resolved = resolve_reasoning_request(contract, thinking_enabled=thinking, reasoning_effort=inherited)
    return SubagentReasoningRequest(thinking, resolved.reasoning_effort)
