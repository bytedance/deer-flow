"""GuardrailMiddleware - evaluates tool calls against a GuardrailProvider before execution."""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from deerflow.agents.middlewares.audit_context import GUARDRAIL_RECORDER_CONTEXT_KEY, resolve_audit_recorder
from deerflow.authz.outcome import AuthorizationOutcome, put_authorization_outcome
from deerflow.authz.principal import normalize_authz_attributes
from deerflow.authz.verdict import MalformedVerdictError, require_bool_allow
from deerflow.guardrails.provider import GuardrailDecision, GuardrailProvider, GuardrailReason, GuardrailRequest
from deerflow.runtime.events.catalog import MIDDLEWARE_GUARDRAIL_TAG
from deerflow.runtime.user_context import resolve_runtime_owner

logger = logging.getLogger(__name__)

_REASON_MESSAGE_LIMIT = 500


class GuardrailMiddleware(AgentMiddleware[AgentState]):
    """Evaluate tool calls against a GuardrailProvider before execution.

    Denied calls return an error ToolMessage so the agent can adapt.
    If the provider raises, behavior depends on fail_closed:
      - True (default): block the call
      - False: allow it through with a warning
    """

    def __init__(self, provider: GuardrailProvider, *, fail_closed: bool = True, passport: str | None = None):
        self.provider = provider
        self.fail_closed = fail_closed
        self.passport = passport

    def _resolve_policy_identity(self) -> tuple[str, str]:
        """Return ``(policy_id, policy_version)`` without the provider's full declaration.

        Deliberately does not call ``self.provider.release_policy_parameters()``:
        that also computes ``provider_parameters`` (e.g. sorting allow/deny
        lists), which is wasted work on the per-tool-call authorization-outcome
        path that only ever wants these two identity strings.
        """
        policy_id = getattr(self.provider, "policy_id", None)
        if not isinstance(policy_id, str) or not policy_id:
            policy_id = str(getattr(self.provider, "name", type(self.provider).__name__))
        policy_version = getattr(self.provider, "policy_version", None)
        if not isinstance(policy_version, str) or not policy_version:
            policy_version = str(getattr(self.provider, "version", "unknown"))
        return policy_id, policy_version

    def release_policy_parameters(self) -> dict[str, object]:
        provider_parameters: dict[str, object] = {}
        release_parameters = getattr(self.provider, "release_policy_parameters", None)
        if callable(release_parameters):
            declared = release_parameters()
            if isinstance(declared, dict):
                provider_parameters = declared
        policy_id, policy_version = self._resolve_policy_identity()
        return {
            "fail_closed": self.fail_closed,
            "passport": self.passport,
            "policy": {"id": policy_id, "version": policy_version},
            "provider_parameters": provider_parameters,
        }

    @staticmethod
    def _resolve_context(request: ToolCallRequest) -> dict:
        runtime = getattr(request, "runtime", None)
        context = getattr(runtime, "context", None) if runtime is not None else None
        return context if isinstance(context, dict) else {}

    def _build_request(self, request: ToolCallRequest, context: dict) -> GuardrailRequest:
        # The concrete bound tool object (or None for an unregistered/dynamic
        # name): provenance is forwarded as provider context, and the object
        # identity backs the authorization adapter's infrastructure exemption
        # so a same-named foreign tool can never inherit it.
        # Local import: a module-level import of deerflow.tools.tool_provenance
        # pulls in the deerflow.tools package __init__ (builtins → task_tool →
        # subagents), which is circular while the subagent executor is itself
        # being imported. At tool-call time the chain is fully initialized.
        from deerflow.tools.tool_provenance import tool_provenance_context

        tool = getattr(request, "tool", None)
        return GuardrailRequest(
            tool_name=str(request.tool_call.get("name", "")),
            tool_input=request.tool_call.get("args", {}),
            agent_id=self.passport,
            thread_id=context.get("thread_id"),
            is_subagent=bool(context.get("is_subagent")),
            timestamp=datetime.now(UTC).isoformat(),
            user_id=resolve_runtime_owner(getattr(request, "runtime", None)),
            user_role=context.get("user_role"),
            oauth_provider=context.get("oauth_provider"),
            oauth_id=context.get("oauth_id"),
            run_id=context.get("run_id"),
            tool_call_id=request.tool_call.get("id"),
            channel_user_id=context.get("channel_user_id"),
            is_internal=context.get("is_internal") is True,
            authz_attributes=normalize_authz_attributes(context.get("authz_attributes")),
            tool_provenance=tool_provenance_context(tool),
            tool_identity=tool,
        )

    def _build_denied_message(self, request: ToolCallRequest, decision: GuardrailDecision) -> ToolMessage:
        tool_name = str(request.tool_call.get("name", "unknown_tool"))
        tool_call_id = str(request.tool_call.get("id", "missing_id"))
        reason_text = decision.reasons[0].message if decision.reasons else "blocked by guardrail policy"
        reason_code = decision.reasons[0].code if decision.reasons else "oap.denied"
        return ToolMessage(
            content=f"Guardrail denied: tool '{tool_name}' was blocked ({reason_code}). Reason: {reason_text}. Choose an alternative approach.",
            tool_call_id=tool_call_id,
            name=tool_name,
            status="error",
        )

    def _build_authorization_outcome(self, decision: GuardrailDecision, *, degraded: bool = False) -> AuthorizationOutcome:
        """Build the outcome an observer reads.

        ``degraded`` marks an allow that the fail-open policy produced because
        the evaluator produced no usable decision. Such a call is not a policy
        allow, so an observer reading only ``decision`` would otherwise see a
        clean allow that no policy ever granted.
        """
        resolved_policy_id, policy_version = self._resolve_policy_identity()
        policy_id = decision.policy_id or resolved_policy_id
        reason_codes = tuple(reason.code for reason in decision.reasons if reason.code)
        return AuthorizationOutcome(
            decision="allowed" if decision.allow else "denied",
            policy_id=policy_id,
            policy_version=policy_version,
            reason_codes=reason_codes,
            degraded=degraded,
        )

    def _record_guardrail_event(
        self,
        context: dict,
        guardrail_request: GuardrailRequest,
        decision: GuardrailDecision,
        *,
        action: str,
        provider_error: bool,
    ) -> None:
        """Persist a security-relevant guardrail decision to RunJournal.

        This follows the optional-Journal pattern used by existing middleware:
        audit persistence is best-effort and must never change tool execution
        behavior. Runtimes that install neither ``__run_journal`` nor the
        task-tool guardrail recorder skip persistence.
        """
        recorder, _, _ = resolve_audit_recorder(context, recorder_key=GUARDRAIL_RECORDER_CONTEXT_KEY)
        if recorder is None:
            return

        reason_codes = [reason.code for reason in decision.reasons if reason.code]
        reason_messages = [reason.message[:_REASON_MESSAGE_LIMIT] for reason in decision.reasons if reason.message]

        changes = {
            "tool_name": guardrail_request.tool_name,
            "tool_call_id": guardrail_request.tool_call_id,
            "agent_id": guardrail_request.agent_id,
            # Taken from the request so a custom runtime that provides its
            # own journal keeps its subagent attribution.
            "is_subagent": guardrail_request.is_subagent,
            "user_role": guardrail_request.user_role,
            "allow": decision.allow,
            "policy_id": decision.policy_id,
            "reason_codes": reason_codes,
            "reason_messages": reason_messages,
            "fail_closed": self.fail_closed,
            "provider_error": provider_error,
        }

        try:
            recorder.record_middleware(
                tag=MIDDLEWARE_GUARDRAIL_TAG,
                name=type(self).__name__,
                hook="wrap_tool_call",
                action=action,
                changes=changes,
            )
        except Exception:  # noqa: BLE001
            logger.warning("Failed to record middleware:guardrail event", exc_info=True)

    @override
    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        context = self._resolve_context(request)
        gr = self._build_request(request, context)
        try:
            decision = self.provider.evaluate(gr)
            # A verdict whose allow is not a real bool carries no decision, so
            # it is a provider failure rather than an allow. The check is on
            # the exact type: "false" and 1 are both truthy, so only a native
            # bool decides.
            require_bool_allow(decision, provider="GuardrailProvider", method_name="evaluate")
        except GraphBubbleUp:
            # Preserve LangGraph control-flow signals (interrupt/pause/resume).
            raise
        except MalformedVerdictError:
            # A verdict whose allow is not a real bool carries no decision, so
            # it is a provider failure rather than an allow. It follows the
            # configured fail-closed / fail-open policy, and the audit records
            # it under its own reason code so a malformed verdict is
            # distinguishable from a provider that raised.
            logger.exception("Guardrail provider returned a malformed verdict (sync)")
            if self.fail_closed:
                decision = GuardrailDecision(allow=False, reasons=[GuardrailReason(code="oap.malformed_verdict", message="guardrail provider returned a verdict without a bool allow (fail-closed)")])
                self._record_guardrail_event(
                    context,
                    gr,
                    decision,
                    action="deny_tool_call",
                    provider_error=True,
                )
                put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision))
                return self._build_denied_message(request, decision)
            else:
                decision = GuardrailDecision(allow=True, reasons=[GuardrailReason(code="oap.malformed_verdict", message="guardrail provider returned a verdict without a bool allow (fail-open)")])
                self._record_guardrail_event(
                    context,
                    gr,
                    decision,
                    action="allow_tool_call_after_provider_error",
                    provider_error=True,
                )
                put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision, degraded=True))
                return handler(request)
        except Exception:
            logger.exception("Guardrail provider error (sync)")
            if self.fail_closed:
                decision = GuardrailDecision(allow=False, reasons=[GuardrailReason(code="oap.evaluator_error", message="guardrail provider error (fail-closed)")])
                self._record_guardrail_event(
                    context,
                    gr,
                    decision,
                    action="deny_tool_call",
                    provider_error=True,
                )
                put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision))
                return self._build_denied_message(request, decision)
            else:
                decision = GuardrailDecision(allow=True, reasons=[GuardrailReason(code="oap.evaluator_error", message="guardrail provider error (fail-open)")])
                self._record_guardrail_event(
                    context,
                    gr,
                    decision,
                    action="allow_tool_call_after_provider_error",
                    provider_error=True,
                )
                put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision, degraded=True))
                return handler(request)
        put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision))
        if not decision.allow:
            logger.warning("Guardrail denied: tool=%s policy=%s code=%s", gr.tool_name, decision.policy_id, decision.reasons[0].code if decision.reasons else "unknown")
            self._record_guardrail_event(
                context,
                gr,
                decision,
                action="deny_tool_call",
                provider_error=False,
            )
            return self._build_denied_message(request, decision)
        return handler(request)

    @override
    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        context = self._resolve_context(request)
        gr = self._build_request(request, context)
        try:
            decision = await self.provider.aevaluate(gr)
            # A verdict whose allow is not a real bool carries no decision, so
            # it is a provider failure rather than an allow.
            require_bool_allow(decision, provider="GuardrailProvider", method_name="aevaluate")
        except GraphBubbleUp:
            # Preserve LangGraph control-flow signals (interrupt/pause/resume).
            raise
        except MalformedVerdictError:
            # A verdict whose allow is not a real bool carries no decision, so
            # it is a provider failure rather than an allow. It follows the
            # configured fail-closed / fail-open policy, and the audit records
            # it under its own reason code so a malformed verdict is
            # distinguishable from a provider that raised.
            logger.exception("Guardrail provider returned a malformed verdict (async)")
            if self.fail_closed:
                decision = GuardrailDecision(allow=False, reasons=[GuardrailReason(code="oap.malformed_verdict", message="guardrail provider returned a verdict without a bool allow (fail-closed)")])
                self._record_guardrail_event(
                    context,
                    gr,
                    decision,
                    action="deny_tool_call",
                    provider_error=True,
                )
                put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision))
                return self._build_denied_message(request, decision)
            else:
                decision = GuardrailDecision(allow=True, reasons=[GuardrailReason(code="oap.malformed_verdict", message="guardrail provider returned a verdict without a bool allow (fail-open)")])
                self._record_guardrail_event(
                    context,
                    gr,
                    decision,
                    action="allow_tool_call_after_provider_error",
                    provider_error=True,
                )
                put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision, degraded=True))
                return await handler(request)
        except Exception:
            logger.exception("Guardrail provider error (async)")
            if self.fail_closed:
                decision = GuardrailDecision(allow=False, reasons=[GuardrailReason(code="oap.evaluator_error", message="guardrail provider error (fail-closed)")])
                self._record_guardrail_event(
                    context,
                    gr,
                    decision,
                    action="deny_tool_call",
                    provider_error=True,
                )
                put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision))
                return self._build_denied_message(request, decision)
            else:
                decision = GuardrailDecision(allow=True, reasons=[GuardrailReason(code="oap.evaluator_error", message="guardrail provider error (fail-open)")])
                self._record_guardrail_event(
                    context,
                    gr,
                    decision,
                    action="allow_tool_call_after_provider_error",
                    provider_error=True,
                )
                put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision, degraded=True))
                return await handler(request)
        put_authorization_outcome(context, request.tool_call.get("id"), self._build_authorization_outcome(decision))
        if not decision.allow:
            logger.warning("Guardrail denied: tool=%s policy=%s code=%s", gr.tool_name, decision.policy_id, decision.reasons[0].code if decision.reasons else "unknown")
            self._record_guardrail_event(
                context,
                gr,
                decision,
                action="deny_tool_call",
                provider_error=False,
            )
            return self._build_denied_message(request, decision)
        return await handler(request)
