"""Tell a shared model-provider outage apart from an item's own failure.

``LLMErrorHandlingMiddleware`` turns a provider exception into a marked
``AIMessage`` and records why it gave up in ``error_reason``. That reason is
about the endpoint, not about the work: the same request fails for every item
in a batch while the endpoint is down. A durable batch needs to know that,
because spending each item's remaining attempts against a dead service is how
one outage took out 66 queued items in 11 minutes (#8972).

The classification lives here rather than in ``executor`` so it can be imported
(and tested) without pulling in the executor's circular import graph.
"""

from typing import Any

from langchain_core.messages import AIMessage

# Reasons that describe the endpoint rather than this item. ``quota`` and
# ``auth`` also need a human, but waiting does not fix them, and
# ``empty_response`` is about one reply instead of the provider.
PROVIDER_OUTAGE_REASONS = frozenset({"busy", "transient"})


def llm_error_reason(final_state: Any) -> str | None:
    """Return the middleware's reason for the terminal LLM fallback.

    ``_extract_llm_error_fallback`` in the executor returns what the user saw;
    this returns why the middleware gave up. The same last-message rule and the
    same stale-marker reasoning apply: a fallback ``AIMessage`` carries no
    ``tool_calls``, so it always terminates the run and the last ``AIMessage``
    of a subagent state is never a stale parent-history marker.

    Args:
        final_state (`Any`): The subagent's terminal graph state.

    Returns:
        `str | None`: The ``error_reason`` metadata, or ``None`` when the last
        assistant message is not a fallback marker or carries no reason.
    """
    if final_state is None:
        return None

    for message in reversed(final_state.get("messages", [])):
        if not isinstance(message, AIMessage):
            continue

        metadata = message.additional_kwargs
        if metadata.get("deerflow_error_fallback") is not True:
            return None

        reason = metadata.get("error_reason")
        return reason.strip() if isinstance(reason, str) and reason.strip() else None

    return None


def is_provider_outage(final_state: Any) -> bool:
    """Whether the terminal LLM fallback was the provider being unavailable.

    Args:
        final_state (`Any`): The subagent's terminal graph state.

    Returns:
        `bool`: True for the ``busy`` / ``transient`` reasons.
    """
    return llm_error_reason(final_state) in PROVIDER_OUTAGE_REASONS
