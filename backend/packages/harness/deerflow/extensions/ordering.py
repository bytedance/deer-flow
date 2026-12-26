"""Declarative ordering invariants for the middleware stack.

Replaces hand-written index comparisons. Extension-contributed middlewares are
merged before validation runs, so a contribution cannot slip past an invariant,
and the failure names the extension responsible.

A broken invariant is the one hard failure in this system: unlike a missing
observation, it produces wrong behaviour without an error.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache

from deerflow.extensions.isolation import IsolatedMiddleware


@dataclass(frozen=True)
class OrderingConstraint:
    outer: type
    inner: type
    reason: str


def _indices_of(middlewares: Sequence[object], target: type) -> list[int]:
    indices: list[int] = []
    for index, middleware in enumerate(middlewares):
        candidate = middleware.inner if isinstance(middleware, IsolatedMiddleware) else middleware
        if isinstance(candidate, target):
            indices.append(index)
    return indices


def assert_ordering(
    middlewares: Sequence[object],
    provenance: Mapping[int, str],
    constraints: Sequence[OrderingConstraint] | None = None,
) -> None:
    """Raise when a constraint is violated. No-op when both sides are absent."""
    for constraint in constraints if constraints is not None else core_ordering_constraints():
        outer_indices = _indices_of(middlewares, constraint.outer)
        inner_indices = _indices_of(middlewares, constraint.inner)
        if not outer_indices or not inner_indices:
            continue
        if max(outer_indices) < min(inner_indices):
            continue
        violating_indices = [index for index in outer_indices if index >= min(inner_indices)] + [index for index in inner_indices if index <= max(outer_indices)]
        culprits = sorted({source for index in violating_indices if (source := provenance.get(index)) is not None})
        blame = ", ".join(culprits) if culprits else "core middleware order"
        raise RuntimeError(
            f"Middleware ordering constraint violated: {constraint.outer.__name__} must be outer "
            f"(lower index) of every {constraint.inner.__name__}, but found outer indices "
            f"{outer_indices} vs inner indices {inner_indices}. Reason: {constraint.reason}. "
            f"Contributed by: {blame}."
        )


@cache
def core_ordering_constraints() -> tuple[OrderingConstraint, ...]:
    """The host's ordering invariants, resolved on first use.

    Deferred deliberately, and the deferral is about dependency *direction*,
    not just cycles: ``extensions/`` is the layer the middleware layer calls
    into, so importing ``agents.middlewares`` at module scope here would point
    the dependency backwards and close a cycle the moment any middleware
    imports something under ``extensions/`` at module level. Resolution instead
    happens at ``assert_ordering`` time, which already runs inside the
    middleware builder — a forward reference within one layer.

    Returns a plain tuple. The predecessor deferred by way of a ``tuple``
    subclass overriding only ``__iter__``; because a tuple cannot populate its
    own storage after construction, every operation reading that storage
    (``len``, ``bool``, ``in``, indexing, slicing, ``reversed``, ``==``)
    reported an empty sequence while iteration yielded the real constraints.
    Deferring the call instead of faking the value keeps one answer.
    """
    from deerflow.agents.middlewares.artifact_resolution_middleware import ArtifactResolutionMiddleware
    from deerflow.agents.middlewares.context_usage_middleware import ContextUsageMiddleware
    from deerflow.agents.middlewares.deferred_tool_filter_middleware import DeferredToolFilterMiddleware
    from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware
    from deerflow.agents.middlewares.input_sanitization_middleware import InputSanitizationMiddleware
    from deerflow.agents.middlewares.knowledge_scope_middleware import KnowledgeScopeMiddleware
    from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
    from deerflow.agents.middlewares.model_length_finish_reason_middleware import ModelLengthFinishReasonMiddleware
    from deerflow.agents.middlewares.pii_redaction_middleware import PiiRedactionMiddleware
    from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware
    from deerflow.agents.middlewares.run_input_middleware import RunInputReplanMiddleware
    from deerflow.agents.middlewares.safety_finish_reason_middleware import SafetyFinishReasonMiddleware
    from deerflow.agents.middlewares.sandbox_audit_middleware import SandboxAuditMiddleware
    from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware
    from deerflow.agents.middlewares.system_message_coalescing_middleware import SystemMessageCoalescingMiddleware
    from deerflow.agents.middlewares.todo_middleware import TodoMiddleware
    from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
    from deerflow.agents.middlewares.token_usage_middleware import CompletedSubagentUsageMiddleware, TokenUsageMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
    from deerflow.agents.middlewares.tool_output_budget_middleware import ToolOutputBudgetMiddleware
    from deerflow.agents.middlewares.tool_progress_middleware import ToolProgressMiddleware
    from deerflow.agents.middlewares.tool_promotion_audit_middleware import DeferredToolPromotionAuditMiddleware
    from deerflow.agents.middlewares.tool_receipt_middleware import ToolReceiptMiddleware
    from deerflow.agents.middlewares.tool_result_sanitization_middleware import ToolResultSanitizationMiddleware
    from deerflow.approvals.middleware import ToolApprovalMiddleware
    from deerflow.guardrails.middleware import GuardrailMiddleware

    return (
        *(
            OrderingConstraint(
                outer=InputSanitizationMiddleware,
                inner=inner_layer1,
                reason=("InputSanitizationMiddleware must be the outermost Layer-1 model wrapper so every inner middleware sees sanitized messages"),
            )
            for inner_layer1 in (
                KnowledgeScopeMiddleware,
                ToolOutputBudgetMiddleware,
                ToolResultSanitizationMiddleware,
                PiiRedactionMiddleware,
            )
        ),
        OrderingConstraint(
            outer=ToolOutputBudgetMiddleware,
            inner=ToolResultSanitizationMiddleware,
            reason=("ToolResultSanitizationMiddleware must sit inner of ToolOutputBudgetMiddleware so raw tool output has injection tags neutralized before truncation or externalization"),
        ),
        *(
            OrderingConstraint(
                outer=outer_layer1,
                inner=PiiRedactionMiddleware,
                reason=("PiiRedactionMiddleware must sit inner of ToolResultSanitizationMiddleware and ToolOutputBudgetMiddleware so tool results are redacted before tag neutralization and disk externalization"),
            )
            for outer_layer1 in (
                ToolOutputBudgetMiddleware,
                ToolResultSanitizationMiddleware,
            )
        ),
        *(
            OrderingConstraint(
                outer=ReadBeforeWriteMiddleware,
                inner=inner_tool_layer,
                reason=("ReadBeforeWriteMiddleware must sit outside ToolProgressMiddleware and ToolErrorHandlingMiddleware so a blocked write returns immediately without consuming a progress slot"),
            )
            for inner_tool_layer in (
                ToolProgressMiddleware,
                ToolErrorHandlingMiddleware,
            )
        ),
        OrderingConstraint(
            outer=ToolProgressMiddleware,
            inner=ToolErrorHandlingMiddleware,
            reason=("ToolProgressMiddleware reads deerflow_tool_meta in _update_state_from_result, so its wrap_tool_call chain must enclose the ToolErrorHandlingMiddleware step that stamps it"),
        ),
        OrderingConstraint(
            outer=ToolReceiptMiddleware,
            inner=ToolErrorHandlingMiddleware,
            reason=("ToolReceiptMiddleware reads the deerflow_tool_meta status stamped by ToolErrorHandlingMiddleware when building each receipt, so its wrap_tool_call chain must enclose the stamping step"),
        ),
        *(
            OrderingConstraint(
                outer=ToolReceiptMiddleware,
                inner=short_circuiter,
                reason=(f"{short_circuiter.__name__} can return or rebuild a ToolMessage without invoking its handler; ToolReceiptMiddleware must wrap it or those results never get a receipt and the ledger silently gaps"),
            )
            for short_circuiter in (
                ArtifactResolutionMiddleware,
                ToolApprovalMiddleware,
                GuardrailMiddleware,
                SandboxAuditMiddleware,
                ReadBeforeWriteMiddleware,
                ToolProgressMiddleware,
            )
        ),
        *(
            OrderingConstraint(
                outer=ArtifactResolutionMiddleware,
                inner=policy,
                reason="Artifact handles must resolve before argument-sensitive approval, authorization, audit, write and progress policies inspect the call",
            )
            for policy in (ToolApprovalMiddleware, GuardrailMiddleware, SandboxAuditMiddleware, ReadBeforeWriteMiddleware, ToolProgressMiddleware)
        ),
        *(
            OrderingConstraint(
                outer=ToolApprovalMiddleware,
                inner=policy,
                reason=(f"ToolApprovalMiddleware must wrap {policy.__name__} so resumed calls with human-edited arguments are still re-checked by mandatory guardrails, audit, write, progress, and error-handling layers"),
            )
            for policy in (
                GuardrailMiddleware,
                SandboxAuditMiddleware,
                ReadBeforeWriteMiddleware,
                ToolProgressMiddleware,
                ToolErrorHandlingMiddleware,
            )
        ),
        OrderingConstraint(
            outer=DeferredToolPromotionAuditMiddleware,
            inner=DeferredToolFilterMiddleware,
            reason=("DeferredToolPromotionAuditMiddleware must wrap DeferredToolFilterMiddleware so it observes the final tool_search Command after inner result transformers run"),
        ),
        OrderingConstraint(
            outer=ContextUsageMiddleware,
            inner=SystemMessageCoalescingMiddleware,
            reason=("ContextUsageMiddleware must inspect the model request before SystemMessageCoalescingMiddleware merges SystemMessages and overwrites per-section provenance"),
        ),
        OrderingConstraint(
            outer=LoopDetectionMiddleware,
            inner=SubagentLimitMiddleware,
            reason=("after_model runs in reverse order; SubagentLimitMiddleware must cap parallel task calls before LoopDetectionMiddleware records the batch that reaches the tools node"),
        ),
        *(
            OrderingConstraint(
                outer=LoopDetectionMiddleware,
                inner=finish_guard,
                reason=(f"after_model runs in reverse order; {finish_guard.__name__} must strip truncated tool_calls before LoopDetectionMiddleware accounts on the response"),
            )
            for finish_guard in (
                ModelLengthFinishReasonMiddleware,
                SafetyFinishReasonMiddleware,
            )
        ),
        *(
            OrderingConstraint(
                outer=downstream_after_model,
                inner=RunInputReplanMiddleware,
                reason=(
                    "after_model runs in reverse order; RunInputReplanMiddleware must discard obsolete tool calls before downstream guards record unexecuted delegations, todo reminders, token attribution, loop history, or subagent limits"
                ),
            )
            for downstream_after_model in (
                DurableContextMiddleware,
                TodoMiddleware,
                TokenUsageMiddleware,
                LoopDetectionMiddleware,
                SubagentLimitMiddleware,
            )
        ),
        OrderingConstraint(
            outer=RunInputReplanMiddleware,
            inner=TokenBudgetMiddleware,
            reason=("after_model runs in reverse order; TokenBudgetMiddleware must charge billable tokens and enforce token_capped before RunInputReplanMiddleware jumps back to the model"),
        ),
        OrderingConstraint(
            outer=RunInputReplanMiddleware,
            inner=CompletedSubagentUsageMiddleware,
            reason=("after_model runs in reverse order; CompletedSubagentUsageMiddleware must backfill completed child usage before RunInputReplanMiddleware jumps back to the model"),
        ),
        OrderingConstraint(
            outer=TokenBudgetMiddleware,
            inner=CompletedSubagentUsageMiddleware,
            reason=("after_model runs in reverse order; CompletedSubagentUsageMiddleware must backfill completed child usage before TokenBudgetMiddleware enforces the per-run token budget"),
        ),
        OrderingConstraint(
            outer=RunInputReplanMiddleware,
            inner=ModelLengthFinishReasonMiddleware,
            reason=("after_model runs in reverse order; ModelLengthFinishReasonMiddleware must clear tool_calls and stamp model_length_capped before RunInputReplanMiddleware can replan into another model call"),
        ),
        OrderingConstraint(
            outer=RunInputReplanMiddleware,
            inner=SafetyFinishReasonMiddleware,
            reason=("after_model runs in reverse order; SafetyFinishReasonMiddleware must clear tool_calls and stamp safety_capped before RunInputReplanMiddleware can replan into another model call"),
        ),
    )
