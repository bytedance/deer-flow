"""Tests for the guardrail middleware and built-in providers."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from langgraph.errors import GraphBubbleUp

from deerflow.authz.adapter import GuardrailAuthorizationAdapter
from deerflow.authz.outcome import pop_authorization_outcome
from deerflow.authz.provider import AuthzDecision, AuthzReason
from deerflow.guardrails.builtin import AllowlistProvider
from deerflow.guardrails.middleware import GuardrailMiddleware
from deerflow.guardrails.provider import GuardrailDecision, GuardrailReason, GuardrailRequest

# --- Helpers ---


class _FakeRuntime:
    def __init__(self, context: dict | None = None):
        self.context = context or {}


class _FakeJournal:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.calls: list[dict] = []

    def record_middleware(self, **kwargs):
        if self.fail:
            raise RuntimeError("journal unavailable")
        self.calls.append(kwargs)


def _make_tool_call_request(
    name: str = "bash",
    args: dict | None = None,
    call_id: str = "call_1",
    *,
    context: dict | None = None,
):
    """Create a mock ToolCallRequest."""
    req = MagicMock()
    req.tool_call = {"name": name, "args": args or {}, "id": call_id}
    req.runtime = _FakeRuntime(context)
    return req


class _AllowAllProvider:
    name = "allow-all"

    def evaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        return GuardrailDecision(allow=True, reasons=[GuardrailReason(code="oap.allowed")])

    async def aevaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        return self.evaluate(request)


class _DenyAllProvider:
    name = "deny-all"

    def evaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        return GuardrailDecision(
            allow=False,
            reasons=[GuardrailReason(code="oap.denied", message="all tools blocked")],
            policy_id="test.deny.v1",
        )

    async def aevaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        return self.evaluate(request)


class _ExplodingProvider:
    name = "exploding"

    def evaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        raise RuntimeError("provider crashed")

    async def aevaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        raise RuntimeError("provider crashed")


class _MalformedAllowProvider:
    """A provider that returns a verdict whose ``allow`` is not a real ``bool``.

    ``GuardrailDecision`` is a plain dataclass, so the ``allow: bool``
    annotation is not enforced. A custom or remote provider can therefore
    hand back ``allow="false"`` and the middleware reads it as a truth value.
    """

    name = "malformed-allow"

    def __init__(self, allow):
        self.allow = allow

    def evaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        return GuardrailDecision(allow=self.allow, reasons=[GuardrailReason(code="oap.allowed")])

    async def aevaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        return self.evaluate(request)


# --- AllowlistProvider tests ---


class TestAllowlistProvider:
    def test_release_policy_contract_has_stable_identity_and_effective_rules(self):
        provider = AllowlistProvider(
            allowed_tools=["web_search", "read_file"],
            denied_tools=["bash"],
        )
        middleware = GuardrailMiddleware(provider, fail_closed=True, passport="ops-policy")

        policy = middleware.release_policy_parameters()

        assert policy == {
            "fail_closed": True,
            "passport": "ops-policy",
            "policy": {
                "id": "deerflow.guardrails.allowlist",
                "version": "1.0.0",
            },
            "provider_parameters": {
                "allowed_tools": ["read_file", "web_search"],
                "denied_tools": ["bash"],
            },
        }

    def test_no_restrictions_allows_all(self):
        provider = AllowlistProvider()
        req = GuardrailRequest(tool_name="bash", tool_input={})
        decision = provider.evaluate(req)
        assert decision.allow is True

    def test_denied_tools(self):
        provider = AllowlistProvider(denied_tools=["bash", "write_file"])
        req = GuardrailRequest(tool_name="bash", tool_input={})
        decision = provider.evaluate(req)
        assert decision.allow is False
        assert decision.reasons[0].code == "oap.tool_not_allowed"

    def test_denied_tools_allows_unlisted(self):
        provider = AllowlistProvider(denied_tools=["bash"])
        req = GuardrailRequest(tool_name="web_search", tool_input={})
        decision = provider.evaluate(req)
        assert decision.allow is True

    def test_allowed_tools_blocks_unlisted(self):
        provider = AllowlistProvider(allowed_tools=["web_search", "read_file"])
        req = GuardrailRequest(tool_name="bash", tool_input={})
        decision = provider.evaluate(req)
        assert decision.allow is False

    def test_allowed_tools_allows_listed(self):
        provider = AllowlistProvider(allowed_tools=["web_search"])
        req = GuardrailRequest(tool_name="web_search", tool_input={})
        decision = provider.evaluate(req)
        assert decision.allow is True

    def test_empty_allowlist_blocks_all(self):
        """An explicitly empty allowlist means "permit no tools" and must fail closed.

        Regression test: a truthiness check would collapse ``[]`` into the
        ``None`` sentinel ("no allowlist -> allow all"), silently letting every
        tool through when the operator intended to permit none.
        """
        provider = AllowlistProvider(allowed_tools=[])
        for tool in ("bash", "web_search", "read_file"):
            decision = provider.evaluate(GuardrailRequest(tool_name=tool, tool_input={}))
            assert decision.allow is False, f"empty allowlist should block {tool!r}"
            assert decision.reasons[0].code == "oap.tool_not_allowed"

    def test_both_allowed_and_denied(self):
        provider = AllowlistProvider(allowed_tools=["bash", "web_search"], denied_tools=["bash"])
        # bash is in both: allowlist passes, denylist blocks
        req = GuardrailRequest(tool_name="bash", tool_input={})
        decision = provider.evaluate(req)
        assert decision.allow is False

    def test_async_delegates_to_sync(self):
        provider = AllowlistProvider(denied_tools=["bash"])
        req = GuardrailRequest(tool_name="bash", tool_input={})
        decision = asyncio.run(provider.aevaluate(req))
        assert decision.allow is False


# --- GuardrailMiddleware tests ---


class TestGuardrailMiddleware:
    def test_allowed_tool_passes_through(self):
        mw = GuardrailMiddleware(_AllowAllProvider())
        req = _make_tool_call_request("web_search")
        expected = MagicMock()
        handler = MagicMock(return_value=expected)
        result = mw.wrap_tool_call(req, handler)
        handler.assert_called_once_with(req)
        assert result is expected

    def test_denied_tool_returns_error_message(self):
        mw = GuardrailMiddleware(_DenyAllProvider())
        req = _make_tool_call_request("bash")
        handler = MagicMock()
        result = mw.wrap_tool_call(req, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert "oap.denied" in result.content
        assert result.name == "bash"

    def test_fail_closed_on_provider_error(self):
        mw = GuardrailMiddleware(_ExplodingProvider(), fail_closed=True)
        req = _make_tool_call_request("bash")
        handler = MagicMock()
        result = mw.wrap_tool_call(req, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert "oap.evaluator_error" in result.content

    def test_fail_open_on_provider_error(self):
        mw = GuardrailMiddleware(_ExplodingProvider(), fail_closed=False)
        req = _make_tool_call_request("bash")
        expected = MagicMock()
        handler = MagicMock(return_value=expected)
        result = mw.wrap_tool_call(req, handler)
        handler.assert_called_once_with(req)
        assert result is expected

    @pytest.mark.parametrize("allow", ["false", "deny", 1], ids=["string-false", "string-deny", "int-one"])
    def test_malformed_allow_is_not_read_as_an_allow(self, allow):
        """A verdict whose allow is not a real bool carries no decision.

        ``GuardrailDecision`` is a plain dataclass, so the ``allow: bool``
        annotation is not enforced. A non-empty string and the integer 1 are
        both truthy, so reading the field as a truth value turns a verdict
        that expressed no decision into an allow. The provider's malformed
        return must follow the configured fail-closed path instead.
        """
        mw = GuardrailMiddleware(_MalformedAllowProvider(allow), fail_closed=True)
        req = _make_tool_call_request("bash", call_id="malformed-1")
        handler = MagicMock()
        result = mw.wrap_tool_call(req, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert "oap.malformed_verdict" in result.content

    @pytest.mark.parametrize("allow", ["false", "deny", 1], ids=["string-false", "string-deny", "int-one"])
    def test_async_malformed_allow_is_not_read_as_an_allow(self, allow):
        mw = GuardrailMiddleware(_MalformedAllowProvider(allow), fail_closed=True)
        req = _make_tool_call_request("bash", call_id="malformed-2")
        expected = MagicMock()
        calls = []

        async def handler(r):
            calls.append(r)
            return expected

        async def run():
            return await mw.awrap_tool_call(req, handler)

        result = asyncio.run(run())
        assert calls == [], "the malformed verdict was read as an allow and the tool ran"
        assert result.status == "error"
        assert "oap.malformed_verdict" in result.content

    @pytest.mark.parametrize("allow", ["false", "deny", 1], ids=["string-false", "string-deny", "int-one"])
    def test_malformed_allow_is_not_audited_as_allowed(self, allow):
        """The audit must not record a malformed verdict as an allow."""
        mw = GuardrailMiddleware(_MalformedAllowProvider(allow), fail_closed=True)
        req = _make_tool_call_request("bash", call_id="malformed-3")
        mw.wrap_tool_call(req, MagicMock())
        outcome = pop_authorization_outcome(req.runtime.context, "malformed-3")
        assert outcome is not None
        assert outcome.decision == "denied"
        assert "oap.malformed_verdict" in outcome.reason_codes

    def test_malformed_allow_follows_the_fail_open_policy(self):
        """A malformed verdict is a provider failure, so fail-open still applies."""
        mw = GuardrailMiddleware(_MalformedAllowProvider("false"), fail_closed=False)
        req = _make_tool_call_request("bash", call_id="malformed-4")
        expected = MagicMock()
        handler = MagicMock(return_value=expected)
        result = mw.wrap_tool_call(req, handler)
        handler.assert_called_once_with(req)
        assert result is expected
        outcome = pop_authorization_outcome(req.runtime.context, "malformed-4")
        assert outcome is not None
        assert outcome.decision == "allowed"
        assert "oap.malformed_verdict" in outcome.reason_codes
        # A fail-open allow is not a policy allow, so it must not look like a
        # clean one to an observer that reads only ``decision``.
        assert outcome.degraded is True

    def test_a_malformed_verdict_is_never_audited_as_a_clean_allow(self):
        """No malformed verdict may reach the audit as an unmarked allow."""
        for fail_closed in (True, False):
            mw = GuardrailMiddleware(_MalformedAllowProvider("false"), fail_closed=fail_closed)
            req = _make_tool_call_request("bash", call_id=f"malformed-degraded-{fail_closed}")
            mw.wrap_tool_call(req, MagicMock())
            outcome = pop_authorization_outcome(req.runtime.context, f"malformed-degraded-{fail_closed}")
            assert outcome is not None
            assert outcome.reason_codes == ("oap.malformed_verdict",)
            if fail_closed:
                assert outcome.decision == "denied"
                assert outcome.degraded is False
            else:
                assert outcome.degraded is True

    def test_a_provider_error_fail_open_is_also_degraded(self):
        """The marker covers every fail-open allow, not only malformed verdicts."""
        mw = GuardrailMiddleware(_ExplodingProvider(), fail_closed=False)
        req = _make_tool_call_request("bash", call_id="evaluator-degraded")
        mw.wrap_tool_call(req, MagicMock())
        outcome = pop_authorization_outcome(req.runtime.context, "evaluator-degraded")
        assert outcome is not None
        assert outcome.decision == "allowed"
        assert outcome.degraded is True

    def test_a_policy_allow_is_not_degraded(self):
        """A real allow is a policy decision, so it carries no marker."""
        mw = GuardrailMiddleware(_AllowAllProvider())
        req = _make_tool_call_request("bash", call_id="policy-allow")
        mw.wrap_tool_call(req, MagicMock())
        outcome = pop_authorization_outcome(req.runtime.context, "policy-allow")
        assert outcome is not None
        assert outcome.decision == "allowed"
        assert outcome.degraded is False

    # End-to-end through the authorization adapter: the adapter raises the
    # malformed-verdict error itself, so the middleware must still recognise
    # it and apply its own policy rather than treating it as an opaque
    # provider failure.
    @pytest.mark.parametrize("allow", ["false", "deny", 1], ids=["string-false", "string-deny", "int-one"])
    def test_malformed_allow_through_the_authorization_adapter_is_refused(self, allow):
        """A malformed AuthzDecision must not reach the tool as an allow."""

        class _MalformedAuthzProvider:
            name = "malformed-authz"

            def authorize(self, request):
                return AuthzDecision(allow=allow, reasons=[AuthzReason(code="test.allowed")])

            async def aauthorize(self, request):
                return self.authorize(request)

            def filter_resources(self, principal, resource_type, candidates):
                return list(candidates)

        mw = GuardrailMiddleware(GuardrailAuthorizationAdapter(_MalformedAuthzProvider()), fail_closed=True)
        req = _make_tool_call_request("bash", call_id="adapter-malformed-1")
        handler = MagicMock()
        result = mw.wrap_tool_call(req, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert "oap.malformed_verdict" in result.content
        outcome = pop_authorization_outcome(req.runtime.context, "adapter-malformed-1")
        assert outcome is not None
        assert outcome.decision == "denied"
        assert "oap.malformed_verdict" in outcome.reason_codes

    @pytest.mark.parametrize("allow", ["false", "deny", 1], ids=["string-false", "string-deny", "int-one"])
    def test_async_malformed_allow_through_the_authorization_adapter_is_refused(self, allow):
        """The async path through the adapter is refused the same way."""

        class _MalformedAuthzProvider:
            name = "malformed-authz"

            def authorize(self, request):
                return AuthzDecision(allow=allow)

            async def aauthorize(self, request):
                return self.authorize(request)

            def filter_resources(self, principal, resource_type, candidates):
                return list(candidates)

        mw = GuardrailMiddleware(GuardrailAuthorizationAdapter(_MalformedAuthzProvider()), fail_closed=True)
        req = _make_tool_call_request("bash", call_id="adapter-malformed-2")
        expected = MagicMock()
        calls = []

        async def handler(r):
            calls.append(r)
            return expected

        async def run():
            return await mw.awrap_tool_call(req, handler)

        result = asyncio.run(run())
        assert calls == [], "the malformed verdict was read as an allow and the tool ran"
        assert result.status == "error"
        assert "oap.malformed_verdict" in result.content
        outcome = pop_authorization_outcome(req.runtime.context, "adapter-malformed-2")
        assert outcome is not None
        assert outcome.decision == "denied"
        assert "oap.malformed_verdict" in outcome.reason_codes

    def test_malformed_allow_through_the_authorization_adapter_follows_fail_open(self):
        """Fail-open still applies to a malformed verdict from the adapter."""

        class _MalformedAuthzProvider:
            name = "malformed-authz"

            def authorize(self, request):
                return AuthzDecision(allow="false")

            async def aauthorize(self, request):
                return self.authorize(request)

            def filter_resources(self, principal, resource_type, candidates):
                return list(candidates)

        mw = GuardrailMiddleware(GuardrailAuthorizationAdapter(_MalformedAuthzProvider()), fail_closed=False)
        req = _make_tool_call_request("bash", call_id="adapter-malformed-3")
        expected = MagicMock()
        handler = MagicMock(return_value=expected)
        result = mw.wrap_tool_call(req, handler)
        handler.assert_called_once_with(req)
        assert result is expected
        outcome = pop_authorization_outcome(req.runtime.context, "adapter-malformed-3")
        assert outcome is not None
        assert outcome.decision == "allowed"
        assert "oap.malformed_verdict" in outcome.reason_codes
        assert outcome.degraded is True

    @pytest.mark.parametrize("allow", [True, False], ids=["allow", "deny"])
    def test_a_real_bool_allow_is_unaffected(self, allow):
        """The check rejects a malformed allow only; a real bool still decides."""
        mw = GuardrailMiddleware(_MalformedAllowProvider(allow), fail_closed=True)
        req = _make_tool_call_request("bash")
        expected = MagicMock()
        handler = MagicMock(return_value=expected)
        result = mw.wrap_tool_call(req, handler)
        if allow:
            handler.assert_called_once_with(req)
            assert result is expected
        else:
            handler.assert_not_called()
            assert result.status == "error"

    def test_passport_passed_as_agent_id(self):
        captured = {}

        class CapturingProvider:
            name = "capture"

            def evaluate(self, request):
                captured["agent_id"] = request.agent_id
                return GuardrailDecision(allow=True)

            async def aevaluate(self, request):
                return self.evaluate(request)

        mw = GuardrailMiddleware(CapturingProvider(), passport="./guardrails/passport.json")
        req = _make_tool_call_request("bash")
        mw.wrap_tool_call(req, MagicMock())
        assert captured["agent_id"] == "./guardrails/passport.json"

    def test_decision_contains_oap_reason_codes(self):
        mw = GuardrailMiddleware(_DenyAllProvider())
        req = _make_tool_call_request("bash")
        result = mw.wrap_tool_call(req, MagicMock())
        assert "oap.denied" in result.content
        assert "all tools blocked" in result.content

    def test_deny_with_empty_reasons_uses_fallback(self):
        """Provider returns deny with empty reasons list -- middleware uses fallback text."""

        class EmptyReasonProvider:
            name = "empty-reason"

            def evaluate(self, request):
                return GuardrailDecision(allow=False, reasons=[])

            async def aevaluate(self, request):
                return self.evaluate(request)

        mw = GuardrailMiddleware(EmptyReasonProvider())
        req = _make_tool_call_request("bash")
        result = mw.wrap_tool_call(req, MagicMock())
        assert result.status == "error"
        assert "blocked by guardrail policy" in result.content

    def test_empty_tool_name(self):
        """Tool call with empty name is handled gracefully."""
        mw = GuardrailMiddleware(_AllowAllProvider())
        req = _make_tool_call_request("")
        expected = MagicMock()
        handler = MagicMock(return_value=expected)
        result = mw.wrap_tool_call(req, handler)
        assert result is expected

    def test_protocol_isinstance_check(self):
        """AllowlistProvider satisfies GuardrailProvider protocol at runtime."""
        from deerflow.guardrails.provider import GuardrailProvider

        assert isinstance(AllowlistProvider(), GuardrailProvider)

    def test_async_allowed(self):
        mw = GuardrailMiddleware(_AllowAllProvider())
        req = _make_tool_call_request("web_search")
        expected = MagicMock()

        async def handler(r):
            return expected

        async def run():
            return await mw.awrap_tool_call(req, handler)

        result = asyncio.run(run())
        assert result is expected

    def test_async_denied(self):
        mw = GuardrailMiddleware(_DenyAllProvider())
        req = _make_tool_call_request("bash")

        async def handler(r):
            return MagicMock()

        async def run():
            return await mw.awrap_tool_call(req, handler)

        result = asyncio.run(run())
        assert result.status == "error"

    def test_async_fail_closed(self):
        mw = GuardrailMiddleware(_ExplodingProvider(), fail_closed=True)
        req = _make_tool_call_request("bash")

        async def handler(r):
            return MagicMock()

        async def run():
            return await mw.awrap_tool_call(req, handler)

        result = asyncio.run(run())
        assert result.status == "error"

    def test_async_fail_open(self):
        mw = GuardrailMiddleware(_ExplodingProvider(), fail_closed=False)
        req = _make_tool_call_request("bash")
        expected = MagicMock()

        async def handler(r):
            return expected

        async def run():
            return await mw.awrap_tool_call(req, handler)

        result = asyncio.run(run())
        assert result is expected

    def test_graph_bubble_up_not_swallowed(self):
        """GraphBubbleUp (LangGraph interrupt/pause) must propagate, not be caught."""

        class BubbleProvider:
            name = "bubble"

            def evaluate(self, request):
                raise GraphBubbleUp()

            async def aevaluate(self, request):
                raise GraphBubbleUp()

        mw = GuardrailMiddleware(BubbleProvider(), fail_closed=True)
        req = _make_tool_call_request("bash")
        with pytest.raises(GraphBubbleUp):
            mw.wrap_tool_call(req, MagicMock())

    def test_async_graph_bubble_up_not_swallowed(self):
        """Async: GraphBubbleUp must propagate."""

        class BubbleProvider:
            name = "bubble"

            def evaluate(self, request):
                raise GraphBubbleUp()

            async def aevaluate(self, request):
                raise GraphBubbleUp()

        mw = GuardrailMiddleware(BubbleProvider(), fail_closed=True)
        req = _make_tool_call_request("bash")

        async def handler(r):
            return MagicMock()

        async def run():
            return await mw.awrap_tool_call(req, handler)

        with pytest.raises(GraphBubbleUp):
            asyncio.run(run())

    # Journal: a denied tool call records the complete guardrail audit event.
    def test_denied_tool_records_guardrail_event(self):
        journal = _FakeJournal()
        mw = GuardrailMiddleware(_DenyAllProvider(), passport="agent_id")
        req = _make_tool_call_request(
            "bash",
            args={"command": "cat secret.txt"},
            call_id="tool_call_1",
            context={
                "__run_journal": journal,
                "user_role": "user",
            },
        )
        result = mw.wrap_tool_call(req, MagicMock())

        assert result.status == "error"
        assert len(journal.calls) == 1
        event = journal.calls[0]
        assert event["tag"] == "guardrail"
        assert event["name"] == "GuardrailMiddleware"
        assert event["hook"] == "wrap_tool_call"
        assert event["action"] == "deny_tool_call"
        changes = event["changes"]
        assert changes["tool_name"] == "bash"
        assert changes["tool_call_id"] == "tool_call_1"
        assert changes["agent_id"] == "agent_id"
        assert changes["is_subagent"] is False
        assert changes["user_role"] == "user"
        assert changes["allow"] is False
        assert changes["policy_id"] == "test.deny.v1"
        assert changes["reason_codes"] == ["oap.denied"]
        assert changes["reason_messages"] == ["all tools blocked"]
        assert changes["fail_closed"] is True
        assert changes["provider_error"] is False
        assert "tool_input" not in changes
        assert "args" not in changes
        assert "command" not in changes
        assert "user_id" not in changes
        assert "oauth_provider" not in changes
        assert "oauth_id" not in changes

    # Journal: a fail-closed provider error is recorded as a denied tool call.
    def test_fail_closed_provider_error_records_guardrail_event(self):
        journal = _FakeJournal()
        mw = GuardrailMiddleware(_ExplodingProvider(), fail_closed=True)
        req = _make_tool_call_request("bash", context={"__run_journal": journal})
        handler = MagicMock()

        result = mw.wrap_tool_call(req, handler)

        handler.assert_not_called()
        assert result.status == "error"
        assert len(journal.calls) == 1
        event = journal.calls[0]
        assert event["action"] == "deny_tool_call"
        changes = event["changes"]
        assert changes["allow"] is False
        assert changes["reason_codes"] == ["oap.evaluator_error"]
        assert changes["provider_error"] is True
        assert changes["fail_closed"] is True

    # Journal: a fail-open provider error is recorded without blocking the tool.
    def test_fail_open_provider_error_records_guardrail_event_and_allows_handler(self):
        journal = _FakeJournal()
        mw = GuardrailMiddleware(_ExplodingProvider(), fail_closed=False)
        req = _make_tool_call_request("bash", context={"__run_journal": journal})
        expected = MagicMock()
        handler = MagicMock(return_value=expected)

        result = mw.wrap_tool_call(req, handler)

        handler.assert_called_once_with(req)
        assert result is expected
        assert len(journal.calls) == 1
        event = journal.calls[0]
        assert event["action"] == "allow_tool_call_after_provider_error"
        changes = event["changes"]
        assert changes["allow"] is True
        assert changes["reason_codes"] == ["oap.evaluator_error"]
        assert changes["provider_error"] is True
        assert changes["fail_closed"] is False

    # Journal: ordinary allowed decisions do not create guardrail audit events.
    def test_allowed_tool_does_not_record_guardrail_event(self):
        journal = _FakeJournal()
        mw = GuardrailMiddleware(_AllowAllProvider())
        req = _make_tool_call_request("web_search", context={"__run_journal": journal})
        expected = MagicMock()
        handler = MagicMock(return_value=expected)

        result = mw.wrap_tool_call(req, handler)

        assert result is expected
        assert journal.calls == []

    # Journal: a recording failure must not alter the guardrail denial outcome.
    def test_guardrail_event_recording_failure_warns_without_changing_denial(self, caplog):
        journal = _FakeJournal(fail=True)
        mw = GuardrailMiddleware(_DenyAllProvider())
        req = _make_tool_call_request("bash", context={"__run_journal": journal})
        handler = MagicMock()

        with caplog.at_level("WARNING"):
            result = mw.wrap_tool_call(req, handler)

        handler.assert_not_called()
        assert result.status == "error"
        assert "oap.denied" in result.content
        assert "Failed to record middleware:guardrail event" in caplog.text

    # Journal: a task-tool subagent has no journal and records through its recorder.
    def test_subagent_denial_records_through_task_tool_recorder(self):
        recorder = _FakeJournal()
        mw = GuardrailMiddleware(_DenyAllProvider())
        req = _make_tool_call_request("bash", context={"__run_guardrail_recorder": recorder, "is_subagent": True})

        mw.wrap_tool_call(req, MagicMock())

        assert len(recorder.calls) == 1
        event = recorder.calls[0]
        assert event["tag"] == "guardrail"
        assert event["action"] == "deny_tool_call"
        assert event["changes"]["is_subagent"] is True

    # Journal: the async denial path records the same guardrail audit event.
    def test_async_denied_tool_records_guardrail_event(self):
        journal = _FakeJournal()
        mw = GuardrailMiddleware(_DenyAllProvider(), passport="agent_id")
        req = _make_tool_call_request(
            "bash",
            call_id="async_call_1",
            context={"__run_journal": journal},
        )

        async def handler(r):
            return MagicMock()

        async def run():
            return await mw.awrap_tool_call(req, handler)

        result = asyncio.run(run())

        assert result.status == "error"
        assert len(journal.calls) == 1
        event = journal.calls[0]
        assert event["tag"] == "guardrail"
        assert event["hook"] == "wrap_tool_call"
        assert event["action"] == "deny_tool_call"
        changes = event["changes"]
        assert changes["tool_name"] == "bash"
        assert changes["tool_call_id"] == "async_call_1"
        assert changes["agent_id"] == "agent_id"
        assert changes["is_subagent"] is False
        assert changes["allow"] is False
        assert changes["provider_error"] is False

    # Journal: the async fail-open path records the error and still runs the tool.
    def test_async_fail_open_provider_error_records_guardrail_event_and_allows_handler(self):
        journal = _FakeJournal()
        mw = GuardrailMiddleware(_ExplodingProvider(), fail_closed=False)
        req = _make_tool_call_request("bash", context={"__run_journal": journal})
        expected = MagicMock()

        async def handler(r):
            return expected

        async def run():
            return await mw.awrap_tool_call(req, handler)

        result = asyncio.run(run())

        assert result is expected
        assert len(journal.calls) == 1
        event = journal.calls[0]
        assert event["action"] == "allow_tool_call_after_provider_error"
        changes = event["changes"]
        assert changes["allow"] is True
        assert changes["provider_error"] is True
        assert changes["fail_closed"] is False


# Tests for omitted attribution need a genuinely anonymous host.
@pytest.mark.no_auto_user
class TestGuardrailRequestAttribution:
    """Tests for GuardrailRequest runtime attribution fields."""

    def _make_runtime_mock(self, context: dict | None = None):
        runtime = MagicMock()
        runtime.context = context
        return runtime

    def _make_request(self, runtime=None, tool_call: dict | None = None):
        req = MagicMock()
        req.runtime = runtime
        req.tool_call = tool_call or {"name": "bash", "args": {}}
        req.tool = None
        req.state = {}
        return req

    def _capture_guardrail_request(self, req):
        captured = {}

        class CaptureProvider:
            name = "capture"

            def evaluate(self, request):
                captured["request"] = request
                return GuardrailDecision(allow=True)

            async def aevaluate(self, request):
                return self.evaluate(request)

        mw = GuardrailMiddleware(CaptureProvider())
        mw.wrap_tool_call(req, MagicMock())
        return captured["request"]

    def test_no_attribution_fields_are_none(self):
        req = self._make_request(runtime=None, tool_call={"name": "bash", "args": {}})

        guardrail_request = self._capture_guardrail_request(req)

        assert guardrail_request.user_id is None
        assert guardrail_request.user_role is None
        assert guardrail_request.oauth_provider is None
        assert guardrail_request.oauth_id is None
        assert guardrail_request.run_id is None
        assert guardrail_request.tool_call_id is None
        assert guardrail_request.channel_user_id is None
        assert guardrail_request.is_internal is False
        assert guardrail_request.authz_attributes == {}

    def test_only_user_id_present(self):
        runtime = self._make_runtime_mock(context={"user_id": "user_abc"})
        req = self._make_request(runtime=runtime, tool_call={"name": "bash", "args": {}})

        guardrail_request = self._capture_guardrail_request(req)

        assert guardrail_request.user_id == "user_abc"
        assert guardrail_request.user_role is None
        assert guardrail_request.oauth_provider is None
        assert guardrail_request.oauth_id is None
        assert guardrail_request.run_id is None
        assert guardrail_request.tool_call_id is None

    def test_authenticated_user_context_present(self):
        attributes = {"department": "engineering"}
        runtime = self._make_runtime_mock(
            context={
                "user_id": "user_abc",
                "user_role": "admin",
                "oauth_provider": "github",
                "oauth_id": "gh_123",
                "channel_user_id": "channel_123",
                "is_internal": True,
                "authz_attributes": attributes,
            }
        )
        req = self._make_request(runtime=runtime, tool_call={"name": "bash", "args": {}})

        guardrail_request = self._capture_guardrail_request(req)

        assert guardrail_request.user_id == "user_abc"
        assert guardrail_request.user_role == "admin"
        assert guardrail_request.oauth_provider == "github"
        assert guardrail_request.oauth_id == "gh_123"
        assert guardrail_request.channel_user_id == "channel_123"
        assert guardrail_request.is_internal is True
        assert guardrail_request.authz_attributes == {"department": "engineering"}

        attributes["department"] = "changed"
        assert guardrail_request.authz_attributes == {"department": "engineering"}

    def test_non_mapping_authz_attributes_raise_type_error(self):
        runtime = self._make_runtime_mock(context={"authz_attributes": ["not", "a", "mapping"]})
        req = self._make_request(runtime=runtime, tool_call={"name": "bash", "args": {}})

        with pytest.raises(TypeError, match="authz_attributes must be a Mapping"):
            self._capture_guardrail_request(req)

    def test_only_run_id_present(self):
        runtime = self._make_runtime_mock(context={"run_id": "run_xyz"})
        req = self._make_request(runtime=runtime, tool_call={"name": "bash", "args": {}})

        guardrail_request = self._capture_guardrail_request(req)

        assert guardrail_request.user_id is None
        assert guardrail_request.run_id == "run_xyz"
        assert guardrail_request.tool_call_id is None

    def test_only_tool_call_id_present(self):
        req = self._make_request(runtime=None, tool_call={"name": "web_search", "args": {"query": "test"}, "id": "call_42"})

        guardrail_request = self._capture_guardrail_request(req)

        assert guardrail_request.user_id is None
        assert guardrail_request.run_id is None
        assert guardrail_request.tool_call_id == "call_42"

    def test_all_attribution_fields_present(self):
        runtime = self._make_runtime_mock(
            context={
                "user_id": "user_abc",
                "user_role": "user",
                "oauth_provider": "google",
                "oauth_id": "google_123",
                "run_id": "run_xyz",
                "is_subagent": True,
            }
        )
        req = self._make_request(runtime=runtime, tool_call={"name": "bash", "args": {}, "id": "call_all"})

        guardrail_request = self._capture_guardrail_request(req)

        assert guardrail_request.user_id == "user_abc"
        assert guardrail_request.user_role == "user"
        assert guardrail_request.oauth_provider == "google"
        assert guardrail_request.oauth_id == "google_123"
        assert guardrail_request.run_id == "run_xyz"
        assert guardrail_request.tool_call_id == "call_all"
        assert guardrail_request.is_subagent is True

    def test_partial_attribution_fields_present(self):
        runtime = self._make_runtime_mock(context={"user_id": "user_partial"})
        req = self._make_request(runtime=runtime, tool_call={"name": "bash", "args": {}, "id": "call_partial"})

        guardrail_request = self._capture_guardrail_request(req)

        assert guardrail_request.user_id == "user_partial"
        assert guardrail_request.run_id is None
        assert guardrail_request.tool_call_id == "call_partial"

    def test_empty_context_with_tool_call(self):
        runtime = self._make_runtime_mock(context={})
        req = self._make_request(runtime=runtime, tool_call={"name": "bash", "args": {}, "id": "call_empty_context"})

        guardrail_request = self._capture_guardrail_request(req)

        assert guardrail_request.user_id is None
        assert guardrail_request.run_id is None
        assert guardrail_request.tool_call_id == "call_empty_context"


# --- Config tests ---


class TestGuardrailsConfig:
    def test_config_defaults(self):
        from deerflow.config.guardrails_config import GuardrailsConfig

        config = GuardrailsConfig()
        assert config.enabled is False
        assert config.fail_closed is True
        assert config.passport is None
        assert config.provider is None

    def test_config_from_dict(self):
        from deerflow.config.guardrails_config import GuardrailsConfig

        config = GuardrailsConfig.model_validate(
            {
                "enabled": True,
                "fail_closed": False,
                "passport": "./guardrails/passport.json",
                "provider": {
                    "use": "deerflow.guardrails.builtin:AllowlistProvider",
                    "config": {"denied_tools": ["bash"]},
                },
            }
        )
        assert config.enabled is True
        assert config.fail_closed is False
        assert config.passport == "./guardrails/passport.json"
        assert config.provider.use == "deerflow.guardrails.builtin:AllowlistProvider"
        assert config.provider.config == {"denied_tools": ["bash"]}

    def test_singleton_load_and_get(self):
        from deerflow.config.guardrails_config import get_guardrails_config, load_guardrails_config_from_dict, reset_guardrails_config

        try:
            load_guardrails_config_from_dict({"enabled": True, "provider": {"use": "test:Foo"}})
            config = get_guardrails_config()
            assert config.enabled is True
        finally:
            reset_guardrails_config()


class TestGuardrailWritesAuthorizationOutcome:
    def test_allow_writes_allowed_outcome_with_policy_identity(self):
        mw = GuardrailMiddleware(_AllowAllProvider())
        req = _make_tool_call_request(call_id="c1")
        mw.wrap_tool_call(req, MagicMock())
        outcome = pop_authorization_outcome(req.runtime.context, "c1")
        assert outcome is not None
        assert outcome.decision == "allowed"
        assert outcome.reason_codes == ("oap.allowed",)
        assert outcome.policy_id  # non-empty resolved identity

    def test_deny_writes_denied_outcome_with_real_policy_id(self):
        mw = GuardrailMiddleware(_DenyAllProvider())
        req = _make_tool_call_request(call_id="c2")
        mw.wrap_tool_call(req, MagicMock())
        outcome = pop_authorization_outcome(req.runtime.context, "c2")
        assert outcome is not None
        assert outcome.decision == "denied"
        assert outcome.policy_id == "test.deny.v1"
        assert "oap.denied" in outcome.reason_codes

    def test_fail_closed_provider_error_writes_denied_outcome(self):
        mw = GuardrailMiddleware(_ExplodingProvider(), fail_closed=True)
        req = _make_tool_call_request(call_id="c3")
        mw.wrap_tool_call(req, MagicMock())
        outcome = pop_authorization_outcome(req.runtime.context, "c3")
        assert outcome is not None and outcome.decision == "denied"
        assert "oap.evaluator_error" in outcome.reason_codes

    def test_async_allow_writes_allowed_outcome(self):
        mw = GuardrailMiddleware(_AllowAllProvider())
        req = _make_tool_call_request(call_id="c4")

        async def handler(_req):
            return MagicMock()

        asyncio.run(mw.awrap_tool_call(req, handler))
        outcome = pop_authorization_outcome(req.runtime.context, "c4")
        assert outcome is not None and outcome.decision == "allowed"

    def test_recording_the_outcome_does_not_recompute_the_providers_full_declaration(self):
        """Per-tool-call bookkeeping must not pay for provider_parameters.

        ``release_policy_parameters()`` (the middleware's own public method) is
        the expensive path: for AllowlistProvider it sorts the allow/deny sets.
        Building an AuthorizationOutcome only needs policy id/version, so it
        must resolve those directly rather than going through the provider's
        full declaration and discarding everything else.
        """
        calls = 0

        class _CountingProvider(AllowlistProvider):
            def release_policy_parameters(self) -> dict[str, object]:
                nonlocal calls
                calls += 1
                return super().release_policy_parameters()

        mw = GuardrailMiddleware(_CountingProvider(allowed_tools=["bash"]))
        req = _make_tool_call_request(call_id="c5", name="bash")
        mw.wrap_tool_call(req, MagicMock())
        assert calls == 0

        assert mw.release_policy_parameters()["provider_parameters"] == {"allowed_tools": ["bash"], "denied_tools": []}
        assert calls == 1

    def test_the_outcome_store_is_bounded_so_an_unpopped_run_cannot_grow_forever(self):
        """No production caller pops outcomes today, so the store must self-limit."""
        from deerflow.authz.outcome import _MAX_TRACKED_OUTCOMES

        mw = GuardrailMiddleware(_AllowAllProvider())
        # Seeded non-empty: _FakeRuntime's ``context or {}`` fallback would
        # otherwise hand each call an unrelated fresh dict instead of this one.
        context: dict = {"seed": True}
        for i in range(_MAX_TRACKED_OUTCOMES + 10):
            req = _make_tool_call_request(call_id=f"call-{i}", context=context)
            mw.wrap_tool_call(req, MagicMock())

        store = context["__authorization_outcome"]
        assert len(store) == _MAX_TRACKED_OUTCOMES
        assert "call-0" not in store
        assert f"call-{_MAX_TRACKED_OUTCOMES + 9}" in store
