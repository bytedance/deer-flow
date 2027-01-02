"""Private runtime context keys shared across DeerFlow runtime components."""

from collections.abc import Mapping
from typing import Final

MCP_BROWSER_USER_CONTEXT_KEY: Final[str] = "__deerflow_mcp_browser_user"

CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY: Final[str] = "__deerflow_pre_run_message_ids"

# Server-authored checkpoint metadata that binds materialized state to the
# agent policy which produced it. The sentinel is intentionally not a valid
# custom-agent name, so a missing/invalid legacy value cannot be confused with
# the default agent and accidentally authorize a memory write.
CHECKPOINT_AGENT_NAME_METADATA_KEY: Final[str] = "deerflow_agent_name"
DEFAULT_AGENT_NAME_METADATA_VALUE: Final[str] = "__default__"

# Server-owned pinned project snapshot for a run, resolved once at admission
# (spec §7.1). Holds ``{project_id, name, instructions, shelf, shelf_hash}``.
# Clients can never supply it: it is popped from both run-config sections at
# Gateway admission and refused by the run worker's runtime-context merge.
PROJECT_CONTEXT_KEY: Final[str] = "__deerflow_project_context"
AGENT_AUTH_CONTEXT_KEY: Final[str] = "__deerflow_mcp_agent_authority"

# Server-owned owner of the custom agent a run was admitted for; ``None`` for a
# legacy agent that no user owns. Deletion of the agent is blocked for this owner
# only, so assembly must not load another owner's agent of the same name.
AGENT_OWNER_CONTEXT_KEY: Final[str] = "__deerflow_agent_owner"

# Server-owned record of the Lead Agent turns a run has spent (``{"used": n}``),
# installed by the run worker only while ``lead_agent.max_turns`` is in force.
# One record per run: every graph invocation of that run, a Goal continuation
# included, counts against it, while a new run starts from zero. Its presence
# also marks the run's ``recursion_limit`` as a budget derived from the turn
# budget for this run's own middleware chain rather than a caller's value.
LEAD_TURN_BUDGET_CONTEXT_KEY: Final[str] = "__deerflow_lead_turn_budget"


def checkpoint_agent_binding_metadata(metadata: object) -> dict[str, str]:
    """Copy a checkpoint's server-authored agent binding for a state rewrite.

    Callers must pass persisted checkpoint metadata, never request metadata.
    Missing or malformed values remain unbound so memory writes fail closed.
    """
    if not isinstance(metadata, Mapping):
        return {}
    value = metadata.get(CHECKPOINT_AGENT_NAME_METADATA_KEY)
    if not isinstance(value, str) or not value:
        return {}
    return {CHECKPOINT_AGENT_NAME_METADATA_KEY: value}
