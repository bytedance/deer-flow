"""Tests for declarative middleware ordering constraints."""

from __future__ import annotations

import pytest

from deerflow.extensions.isolation import IsolatedMiddleware
from deerflow.extensions.ordering import OrderingConstraint, assert_ordering


class _Outer:
    pass


class _Inner:
    pass


class _Unrelated:
    pass


_CONSTRAINTS = (OrderingConstraint(outer=_Outer, inner=_Inner, reason="outer must wrap inner"),)


def test_correct_order_passes():
    assert_ordering([_Outer(), _Inner()], {}, _CONSTRAINTS)


def test_reversed_order_raises():
    with pytest.raises(RuntimeError, match="outer must wrap inner"):
        assert_ordering([_Inner(), _Outer()], {}, _CONSTRAINTS)


def test_missing_participant_is_not_a_violation():
    """The stack is conditionally built; an absent middleware means the
    constraint simply does not apply."""
    assert_ordering([_Outer(), _Unrelated()], {}, _CONSTRAINTS)
    assert_ordering([_Unrelated()], {}, _CONSTRAINTS)


def test_violation_message_names_the_responsible_extension():
    """Without attribution, an operator cannot tell which extension to remove."""
    stack = [_Inner(), _Outer()]
    provenance = {0: "bad_ext:install"}
    with pytest.raises(RuntimeError) as excinfo:
        assert_ordering(stack, provenance, _CONSTRAINTS)
    assert "bad_ext:install" in str(excinfo.value)


def test_violation_without_extensions_says_core():
    stack = [_Inner(), _Outer()]
    with pytest.raises(RuntimeError) as excinfo:
        assert_ordering(stack, {}, _CONSTRAINTS)
    assert "core" in str(excinfo.value).lower()


def test_violation_does_not_blame_an_uninvolved_extension():
    """Only the two positions in the violating pair can be responsible. A
    provenance entry for some other index — an extension that contributed
    elsewhere in the stack but is not part of this constraint — must not be
    named, even though it is the only entry in `provenance`."""
    stack = [_Inner(), _Outer(), _Unrelated()]
    provenance = {2: "innocent_ext:install"}
    with pytest.raises(RuntimeError) as excinfo:
        assert_ordering(stack, provenance, _CONSTRAINTS)
    message = str(excinfo.value)
    assert "innocent_ext:install" not in message
    assert "core" in message.lower()


def test_reversed_order_raises_when_a_participant_is_wrapped():
    """Extension-contributed middlewares are wrapped in IsolatedMiddleware before
    they reach the merged stack. If _index_of matched only the wrapper's own
    type, a wrapped participant would read as absent and the constraint would
    silently stop being enforced instead of raising — the worst possible failure
    mode for a safety check."""
    stack = [IsolatedMiddleware(_Inner(), "bad_ext:install", lambda d: None), _Outer()]
    with pytest.raises(RuntimeError, match="outer must wrap inner"):
        assert_ordering(stack, {}, _CONSTRAINTS)


def test_every_duplicate_participant_must_satisfy_the_constraint():
    """A valid first pair must not hide a later contributed violation."""
    stack = [_Outer(), _Inner(), _Outer()]

    with pytest.raises(RuntimeError) as exc_info:
        assert_ordering(stack, {2: "late:install"}, _CONSTRAINTS)

    assert "late:install" in str(exc_info.value)


def test_core_constraints_are_declared():
    from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
    from deerflow.agents.middlewares.tool_progress_middleware import ToolProgressMiddleware
    from deerflow.extensions.ordering import core_ordering_constraints

    core_ordering_constraints.cache_clear()  # Prior wiring tests temporarily replace middleware modules.
    pairs = {(c.outer, c.inner) for c in core_ordering_constraints()}
    assert (ToolProgressMiddleware, ToolErrorHandlingMiddleware) in pairs

    from deerflow.agents.middlewares.artifact_resolution_middleware import ArtifactResolutionMiddleware
    from deerflow.agents.middlewares.context_usage_middleware import ContextUsageMiddleware
    from deerflow.agents.middlewares.deferred_tool_filter_middleware import DeferredToolFilterMiddleware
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
    from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
    from deerflow.agents.middlewares.token_usage_middleware import CompletedSubagentUsageMiddleware
    from deerflow.agents.middlewares.tool_output_budget_middleware import ToolOutputBudgetMiddleware
    from deerflow.agents.middlewares.tool_promotion_audit_middleware import DeferredToolPromotionAuditMiddleware
    from deerflow.agents.middlewares.tool_receipt_middleware import ToolReceiptMiddleware
    from deerflow.agents.middlewares.tool_result_sanitization_middleware import ToolResultSanitizationMiddleware
    from deerflow.approvals.middleware import ToolApprovalMiddleware
    from deerflow.guardrails.middleware import GuardrailMiddleware

    for inner_layer1 in (KnowledgeScopeMiddleware, ToolOutputBudgetMiddleware, ToolResultSanitizationMiddleware, PiiRedactionMiddleware):
        assert (InputSanitizationMiddleware, inner_layer1) in pairs
    assert (ToolOutputBudgetMiddleware, ToolResultSanitizationMiddleware) in pairs
    assert (ToolOutputBudgetMiddleware, PiiRedactionMiddleware) in pairs
    assert (ToolResultSanitizationMiddleware, PiiRedactionMiddleware) in pairs

    assert (ReadBeforeWriteMiddleware, ToolProgressMiddleware) in pairs
    assert (ReadBeforeWriteMiddleware, ToolErrorHandlingMiddleware) in pairs

    for policy in (ToolApprovalMiddleware, GuardrailMiddleware, SandboxAuditMiddleware, ReadBeforeWriteMiddleware, ToolProgressMiddleware):
        assert (ArtifactResolutionMiddleware, policy) in pairs
    assert (ToolReceiptMiddleware, ArtifactResolutionMiddleware) in pairs
    assert (ToolReceiptMiddleware, ToolApprovalMiddleware) in pairs
    for policy in (GuardrailMiddleware, SandboxAuditMiddleware, ReadBeforeWriteMiddleware, ToolProgressMiddleware, ToolErrorHandlingMiddleware):
        assert (ToolApprovalMiddleware, policy) in pairs
    assert (DeferredToolPromotionAuditMiddleware, DeferredToolFilterMiddleware) in pairs
    assert (ContextUsageMiddleware, SystemMessageCoalescingMiddleware) in pairs
    assert (LoopDetectionMiddleware, SubagentLimitMiddleware) in pairs
    assert (LoopDetectionMiddleware, ModelLengthFinishReasonMiddleware) in pairs
    assert (LoopDetectionMiddleware, SafetyFinishReasonMiddleware) in pairs
    assert (TokenBudgetMiddleware, CompletedSubagentUsageMiddleware) in pairs
    for inner_guard in (
        TokenBudgetMiddleware,
        CompletedSubagentUsageMiddleware,
        ModelLengthFinishReasonMiddleware,
        SafetyFinishReasonMiddleware,
    ):
        assert (RunInputReplanMiddleware, inner_guard) in pairs
    core_ordering_constraints.cache_clear()


@pytest.mark.parametrize(
    "inner_path",
    [
        ("deerflow.agents.middlewares.token_budget_middleware", "TokenBudgetMiddleware"),
        ("deerflow.agents.middlewares.token_usage_middleware", "CompletedSubagentUsageMiddleware"),
        ("deerflow.agents.middlewares.model_length_finish_reason_middleware", "ModelLengthFinishReasonMiddleware"),
        ("deerflow.agents.middlewares.safety_finish_reason_middleware", "SafetyFinishReasonMiddleware"),
    ],
)
def test_run_input_replan_inner_guards_are_enforced_at_runtime(inner_path):
    import importlib

    from deerflow.agents.middlewares.run_input_middleware import RunInputReplanMiddleware
    from deerflow.extensions.ordering import core_ordering_constraints

    module_name, cls_name = inner_path
    inner_cls = getattr(importlib.import_module(module_name), cls_name)

    core_ordering_constraints.cache_clear()
    try:
        assert_ordering([RunInputReplanMiddleware(), inner_cls.__new__(inner_cls)], {})
        with pytest.raises(RuntimeError, match=f"RunInputReplanMiddleware.*{cls_name}"):
            assert_ordering([inner_cls.__new__(inner_cls), RunInputReplanMiddleware()], {})
    finally:
        core_ordering_constraints.cache_clear()


def test_core_constraints_are_a_plain_tuple():
    """Deferred resolution must not be paid for with an object that reports one
    thing when iterated and another when measured.

    The predecessor was a ``tuple`` subclass whose backing storage stayed empty
    (a tuple cannot fill its own storage after construction), so ``len`` was 0,
    ``bool`` was False, ``in`` was always False and it compared unequal to the
    very tuples tests substitute for it — while iteration yielded the real
    constraints.
    """
    from deerflow.extensions.ordering import core_ordering_constraints

    constraints = core_ordering_constraints()
    iterated = list(constraints)

    assert type(constraints) is tuple
    assert len(constraints) == len(iterated)
    assert bool(constraints) is bool(iterated)
    assert constraints == tuple(iterated)
    assert all(constraint in constraints for constraint in iterated)
    assert constraints[0] is iterated[0]
    assert list(reversed(constraints)) == list(reversed(iterated))


def test_resolution_stays_deferred_until_first_use():
    """Importing this module must not drag in the middleware layer.

    ``extensions/`` is the layer the middleware layer calls into, so resolving
    the table at import time would give it a backward dependency on the layer
    it exists to serve — an import cycle waiting for the first middleware that
    imports anything under ``extensions/`` at module level. Resolution belongs
    at ``assert_ordering`` time, which already runs inside the middleware
    builder.
    """
    import os
    import subprocess
    import sys
    from pathlib import Path

    backend_root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(backend_root), str(backend_root / "packages" / "harness"), os.environ.get("PYTHONPATH", "")])}
    probe = (
        "import sys\n"
        "from deerflow.extensions import ordering\n"
        "targets = ('deerflow.agents.middlewares.tool_progress_middleware', 'deerflow.agents.middlewares.tool_error_handling_middleware')\n"
        "print('after_import', [t for t in targets if t in sys.modules])\n"
        "ordering.core_ordering_constraints()\n"
        "print('after_call', sorted(t for t in targets if t in sys.modules))\n"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env)

    assert result.returncode == 0, result.stderr
    assert "after_import []" in result.stdout, "importing extensions.ordering must not load the middleware layer"
    assert "after_call ['deerflow.agents.middlewares.tool_error_handling_middleware', 'deerflow.agents.middlewares.tool_progress_middleware']" in result.stdout


@pytest.mark.parametrize(
    ("outer_path", "inner_path"),
    [
        (
            ("deerflow.agents.middlewares.input_sanitization_middleware", "InputSanitizationMiddleware"),
            ("deerflow.agents.middlewares.knowledge_scope_middleware", "KnowledgeScopeMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.input_sanitization_middleware", "InputSanitizationMiddleware"),
            ("deerflow.agents.middlewares.tool_output_budget_middleware", "ToolOutputBudgetMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.input_sanitization_middleware", "InputSanitizationMiddleware"),
            ("deerflow.agents.middlewares.tool_result_sanitization_middleware", "ToolResultSanitizationMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.input_sanitization_middleware", "InputSanitizationMiddleware"),
            ("deerflow.agents.middlewares.pii_redaction_middleware", "PiiRedactionMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.tool_output_budget_middleware", "ToolOutputBudgetMiddleware"),
            ("deerflow.agents.middlewares.tool_result_sanitization_middleware", "ToolResultSanitizationMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.tool_output_budget_middleware", "ToolOutputBudgetMiddleware"),
            ("deerflow.agents.middlewares.pii_redaction_middleware", "PiiRedactionMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.tool_result_sanitization_middleware", "ToolResultSanitizationMiddleware"),
            ("deerflow.agents.middlewares.pii_redaction_middleware", "PiiRedactionMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.tool_receipt_middleware", "ToolReceiptMiddleware"),
            ("deerflow.approvals.middleware", "ToolApprovalMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.artifact_resolution_middleware", "ArtifactResolutionMiddleware"),
            ("deerflow.approvals.middleware", "ToolApprovalMiddleware"),
        ),
        (
            ("deerflow.approvals.middleware", "ToolApprovalMiddleware"),
            ("deerflow.guardrails.middleware", "GuardrailMiddleware"),
        ),
        (
            ("deerflow.approvals.middleware", "ToolApprovalMiddleware"),
            ("deerflow.agents.middlewares.sandbox_audit_middleware", "SandboxAuditMiddleware"),
        ),
        (
            ("deerflow.approvals.middleware", "ToolApprovalMiddleware"),
            ("deerflow.agents.middlewares.read_before_write_middleware", "ReadBeforeWriteMiddleware"),
        ),
        (
            ("deerflow.approvals.middleware", "ToolApprovalMiddleware"),
            ("deerflow.agents.middlewares.tool_progress_middleware", "ToolProgressMiddleware"),
        ),
        (
            ("deerflow.approvals.middleware", "ToolApprovalMiddleware"),
            ("deerflow.agents.middlewares.tool_error_handling_middleware", "ToolErrorHandlingMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.read_before_write_middleware", "ReadBeforeWriteMiddleware"),
            ("deerflow.agents.middlewares.tool_progress_middleware", "ToolProgressMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.read_before_write_middleware", "ReadBeforeWriteMiddleware"),
            ("deerflow.agents.middlewares.tool_error_handling_middleware", "ToolErrorHandlingMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.context_usage_middleware", "ContextUsageMiddleware"),
            ("deerflow.agents.middlewares.system_message_coalescing_middleware", "SystemMessageCoalescingMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.tool_promotion_audit_middleware", "DeferredToolPromotionAuditMiddleware"),
            ("deerflow.agents.middlewares.deferred_tool_filter_middleware", "DeferredToolFilterMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.loop_detection_middleware", "LoopDetectionMiddleware"),
            ("deerflow.agents.middlewares.subagent_limit_middleware", "SubagentLimitMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.loop_detection_middleware", "LoopDetectionMiddleware"),
            ("deerflow.agents.middlewares.model_length_finish_reason_middleware", "ModelLengthFinishReasonMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.loop_detection_middleware", "LoopDetectionMiddleware"),
            ("deerflow.agents.middlewares.safety_finish_reason_middleware", "SafetyFinishReasonMiddleware"),
        ),
        (
            ("deerflow.agents.middlewares.token_budget_middleware", "TokenBudgetMiddleware"),
            ("deerflow.agents.middlewares.token_usage_middleware", "CompletedSubagentUsageMiddleware"),
        ),
    ],
)
def test_layer1_tool_and_context_invariants_are_enforced_at_runtime(outer_path, inner_path):
    import importlib

    from deerflow.extensions.ordering import core_ordering_constraints

    outer_mod, outer_name = outer_path
    inner_mod, inner_name = inner_path
    outer_cls = getattr(importlib.import_module(outer_mod), outer_name)
    inner_cls = getattr(importlib.import_module(inner_mod), inner_name)

    core_ordering_constraints.cache_clear()
    try:
        assert_ordering([outer_cls.__new__(outer_cls), inner_cls.__new__(inner_cls)], {})
        with pytest.raises(RuntimeError, match=f"{outer_name}.*{inner_name}"):
            assert_ordering([inner_cls.__new__(inner_cls), outer_cls.__new__(outer_cls)], {})
    finally:
        core_ordering_constraints.cache_clear()


@pytest.mark.parametrize("resolve_handles", [True, False])
def test_real_lead_and_subagent_stacks_satisfy_all_core_constraints(resolve_handles):
    """Full lead (including HITL approval) and subagent stacks satisfy every core constraint."""
    from deerflow.agents.lead_agent.agent import _insert_hitl_approval_middleware, build_middlewares
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares
    from deerflow.approvals.middleware import ToolApprovalMiddleware
    from deerflow.config.app_config import AppConfig
    from deerflow.config.hitl_approval_config import HitlApprovalConfig
    from deerflow.config.pii_redaction_config import PiiRedactionConfig
    from deerflow.config.read_before_write_config import ReadBeforeWriteConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.token_budget_config import TokenBudgetConfig
    from deerflow.config.token_usage_config import TokenUsageConfig
    from deerflow.extensions.ordering import core_ordering_constraints

    app_config = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        pii_redaction=PiiRedactionConfig(enabled=True, token_secret="test-ordering-secret"),
        read_before_write=ReadBeforeWriteConfig(enabled=True),
        token_usage=TokenUsageConfig(enabled=True),
        token_budget=TokenBudgetConfig(enabled=True),
        tool_artifacts={"enabled": resolve_handles, "resolve_handles_in_args": resolve_handles},
        hitl_approval=HitlApprovalConfig(enabled=True),
    )

    core_ordering_constraints.cache_clear()
    try:
        lead_stack = build_middlewares(
            config={"configurable": {"subagent_enabled": True, "is_plan_mode": True}},
            model_name="gpt-4o",
            app_config=app_config,
        )
        _insert_hitl_approval_middleware(lead_stack, [], app_config, supports_resume=True, model_name="gpt-4o")
        assert any(isinstance(mw, ToolApprovalMiddleware) for mw in lead_stack)
        assert_ordering(lead_stack, {})

        subagent_stack = build_subagent_runtime_middlewares(
            app_config=app_config,
            model_name="gpt-4o",
        )
        assert_ordering(subagent_stack, {})
    finally:
        core_ordering_constraints.cache_clear()
