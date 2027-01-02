"""Subagent configuration definitions."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from deerflow.config.prompt_overlay import PromptOverlay

if TYPE_CHECKING:
    from deerflow.config.app_config import AppConfig


@dataclass
class SubagentConfig:
    """Configuration for a subagent.

    Attributes:
        name: Unique identifier for the subagent.
        description: When Claude should delegate to this subagent.
        system_prompt: The system prompt that guides the subagent's behavior.
        tools: Optional list of tool names to allow. If None, inherits all tools.
        disallowed_tools: Optional list of tool names to deny.
        skills: Optional allowlist for skill discovery, activation, and sandbox files.
                If None, inherits the parent agent's available skills (all enabled
                skills when unrestricted). If empty, skills are disabled for this
                subagent. An explicit non-empty list applies independently of the
                parent agent's skill list while remaining subject to host skill
                authorization. Skill bodies load lazily at runtime;
                allowed-tools is compatibility metadata only and never restricts
                this subagent's tools.
        model: Model to use - 'inherit' uses parent's model.
        thinking_enabled: Whether to enable thinking/reasoning for this subagent.
                None means use default (False).
        reasoning_effort: Selected model's reasoning effort or None for its default.
        max_turns: Maximum agent turns — model call plus the tools it runs —
            before stopping. Built-in agents use the value set here
            (general-purpose=150, bash=60) unless the global
            ``subagents.max_turns`` is set. ``turn_budget.py`` converts this
            into the LangGraph ``recursion_limit`` that buys that many turns
            through the assembled middleware chain; it is not passed through as
            a super-step count.
        timeout_seconds: Bare fallback execution-time cap. For built-in agents the
            effective limit is the global ``subagents.timeout_seconds`` (default
            1800 = 30 min), layered on by the registry; this 900 only applies
            when no differing global value exists.
        prompt_overlay: Operator instructions around the complete system message.
    """

    name: str
    description: str
    system_prompt: str | None = None
    tools: list[str] | None = None
    disallowed_tools: list[str] | None = field(default_factory=lambda: ["task"])
    skills: list[str] | None = None
    model: str = "inherit"
    thinking_enabled: bool | None = None
    reasoning_effort: str | None = None
    max_turns: int = 50
    timeout_seconds: int = 900
    prompt_overlay: PromptOverlay = field(default_factory=PromptOverlay)


def _default_model_name(app_config: "AppConfig") -> str:
    if not app_config.models:
        raise ValueError("No chat models are configured. Please configure at least one model in config.yaml.")
    return app_config.models[0].name


def resolve_subagent_model_name(config: SubagentConfig, parent_model: str | None, *, app_config: "AppConfig | None" = None) -> str:
    """Resolve the effective model name a subagent should use."""
    if config.model != "inherit":
        return config.model

    if parent_model is not None:
        return parent_model

    if app_config is None:
        from deerflow.config import get_app_config

        app_config = get_app_config()
    return _default_model_name(app_config)


def resolve_subagent_skills(
    config: SubagentConfig,
    parent_available_skills: Iterable[str] | None,
    *,
    restrict_to_parent: bool = False,
) -> list[str] | None:
    """Resolve the effective subagent skill allowlist.

    - ``config.skills is None``: inherit ``parent_available_skills`` (``None``
      keeps all enabled skills; a restricted list preserves the parent policy).
    - ``config.skills == []``: disable all skills for this subagent.
    - ``config.skills`` non-empty: apply the subagent's explicit skill list
      within a scoped thread's effective parent list. Other callers keep explicit
      subagent selection. Host authorization applies when loading and activating.
    """
    if restrict_to_parent:
        parent_names = set(parent_available_skills or ())
        if config.skills is not None:
            return [name for name in dict.fromkeys(config.skills) if name in parent_names]
        return sorted(parent_names)
    if config.skills is not None:
        return list(dict.fromkeys(config.skills))
    if parent_available_skills is None:
        return None
    return list(dict.fromkeys(parent_available_skills))
