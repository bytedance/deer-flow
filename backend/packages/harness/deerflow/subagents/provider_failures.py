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

from langchain_core.messages import AIMessage, ToolMessage

# Reasons that describe the endpoint rather than this item. ``quota`` and
# ``auth`` also need a human, but waiting does not fix them, and
# ``empty_response`` is about one reply instead of the provider.
#
# This is the *item*-level judgement: it answers "is a later attempt worth
# making". A rate limit lands here too — the middleware reports it as
# ``transient`` — and that is deliberate, because the item really can wait it
# out. Whether the whole batch should pause is a stronger claim, and it is
# decided by ``batch_service._has_provider_unavailable_fallback``, which also
# weighs the status code and the provider's error code.
PROVIDER_OUTAGE_REASONS = frozenset({"busy", "transient", "circuit_open"})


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
    """Whether the terminal LLM fallback is worth another attempt later.

    This is the item-level question only: it reads the reason and nothing else,
    so a rate limit counts (the item can wait it out). Pausing the batch needs
    the stricter judgement in ``batch_service``.

    Args:
        final_state (`Any`): The subagent's terminal graph state.

    Returns:
        `bool`: True for the ``busy`` / ``transient`` / ``circuit_open`` reasons.
    """
    return llm_error_reason(final_state) in PROVIDER_OUTAGE_REASONS


def tool_ran(final_state: Any) -> bool:
    """Whether this attempt executed a tool before the outage ended it.

    A provider outage refunds the attempt so the item can come back later
    without spending its budget. That refund is only honest while nothing has
    run: once a tool has executed, the turn has had side effects, and handing
    the attempt back lets the item run its tools more often than the batch's
    ``max_attempts`` allows. Such an attempt has to be charged instead.

    A ``ToolMessage`` in the terminal state is the signal: it is the only
    message that means work actually happened. An ``AIMessage`` that merely
    carries ``tool_calls`` does not count — a run cut short ends with one of
    those and the middleware answers it itself, so no tool ran.

    Args:
        final_state (`Any`): The subagent's terminal graph state.

    Returns:
        `bool`: True when at least one tool result reached the state.
    """
    if final_state is None:
        return False

    for message in final_state.get("messages", []):
        if isinstance(message, ToolMessage):
            return True
        if isinstance(message, dict) and message.get("type") == "tool":
            return True
    return False
