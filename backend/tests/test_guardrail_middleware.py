"""Tests for the guardrail middleware and built-in providers."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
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


class TestGuardrailTaskDenialStatusContract:
    @pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
    @pytest.mark.parametrize("provider_kind", ["deny", "fail_closed_error"])
    def test_denied_task_stamps_failed_subagent_metadata(self, asynchronous, provider_kind):
        from deerflow.subagents.status_contract import read_subagent_result_metadata

        provider = _DenyAllProvider() if provider_kind == "deny" else _ExplodingProvider()
        mw = GuardrailMiddleware(provider, fail_closed=True)
        req = _make_tool_call_request(
            name="task",
            args={"description": "Research OAuth", "prompt": "Check OAuth", "subagent_type": "general-purpose"},
            call_id="call_task_1",
        )
        if asynchronous:

            async def _handler(_req):
                raise AssertionError("denied task must not execute")

            result = asyncio.run(mw.awrap_tool_call(req, _handler))
        else:
            handler = MagicMock()
            result = mw.wrap_tool_call(req, handler)
            handler.assert_not_called()

        metadata = read_subagent_result_metadata(result.additional_kwargs)
        assert metadata is not None
        assert metadata["status"] == "failed"
        expected_code = "oap.denied" if provider_kind == "deny" else "oap.evaluator_error"
        assert expected_code in metadata["error"]

    def test_denied_task_with_empty_reason_message_omits_trailing_colon(self):
        from deerflow.subagents.status_contract import read_subagent_result_metadata

        class _CodeOnlyDenyProvider:
            name = "code-only"

            def evaluate(self, request):
                return GuardrailDecision(allow=False, reasons=[GuardrailReason(code="oap.denied", message="")])

            async def aevaluate(self, request):
                return self.evaluate(request)

        mw = GuardrailMiddleware(_CodeOnlyDenyProvider())
        result = mw.wrap_tool_call(_make_tool_call_request(name="task", call_id="call_code_only"), MagicMock())
        metadata = read_subagent_result_metadata(result.additional_kwargs)
        assert metadata == {"status": "failed", "error": "Guardrail denied (oap.denied)"}

    def test_non_task_denial_does_not_stamp_subagent_metadata(self):
        from deerflow.subagents.status_contract import read_subagent_result_metadata

        mw = GuardrailMiddleware(_DenyAllProvider())
        result = mw.wrap_tool_call(_make_tool_call_request(name="bash", call_id="call_bash"), MagicMock())
        assert read_subagent_result_metadata(result.additional_kwargs) is None

    @pytest.mark.asyncio
    async def test_guardrail_denied_task_settles_delegation_ledger_on_real_graph(self):
        from _agent_e2e_helpers import build_single_tool_call_model
        from langchain.agents import create_agent
        from langchain_core.tools import tool
        from langgraph.checkpoint.memory import InMemorySaver

        from deerflow.agents.middlewares.delegation_ledger import render_delegation_ledger
        from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware

        executed: list[str] = []

        @tool("task")
        def fake_task(description: str, prompt: str, subagent_type: str = "general-purpose") -> str:
            """Delegate a task."""
            executed.append(description)
            return "ran"

        model = build_single_tool_call_model(
            tool_name="task",
            tool_args={"description": "Research OAuth flows", "prompt": "Check OAuth flows", "subagent_type": "general-purpose"},
            tool_call_id="call_task_guardrail",
        )
        guardrail = GuardrailMiddleware(AllowlistProvider(denied_tools=["task"]))
        graph = create_agent(model, tools=[fake_task], middleware=[guardrail], checkpointer=InMemorySaver())
        result = await graph.ainvoke(
            {"messages": [("user", "Research OAuth flows")]},
            {"configurable": {"thread_id": "guardrail-task-ledger"}},
        )

        assert executed == []
        update = await DurableContextMiddleware().abefore_model(result, None)
        (entry,) = update["delegations"]
        assert entry["status"] == "failed"
        assert "oap.tool_not_allowed" in entry["result_brief"]
        rendered = render_delegation_ledger(update["delegations"])
        assert "[failed]" in rendered
        assert "[in_progress]" not in rendered
        assert "do NOT delegate again" not in rendered
        assert "may retry with a changed plan" in rendered


class TestMalformedDecisionAllowValidation:
    """Regression tests for issue #9799: non-bool allow verdicts must be treated as provider errors."""

    @staticmethod
    def _guardrail_provider(returned_decision):
        class _MalformedGuardrailProvider:
            name = "malformed-guardrail"

            def evaluate(self, request: GuardrailRequest):
                return returned_decision

            async def aevaluate(self, request: GuardrailRequest):
                return returned_decision

        return _MalformedGuardrailProvider()

    @staticmethod
    def _authz_provider(returned_decision):
        class _MalformedAuthzProvider:
            name = "malformed-authz"

            def authorize(self, request):
                return returned_decision

            async def aauthorize(self, request):
                return returned_decision

            def filter_resources(self, principal, resource_type, candidates):
                return list(candidates)

        return _MalformedAuthzProvider()

    @staticmethod
    def _make_guardrail_request(tool_name: str = "bash") -> GuardrailRequest:
        return GuardrailRequest(tool_name=tool_name, tool_input={}, tool_call_id="c-authz")

    @pytest.mark.parametrize("malformed_allow", ["false", "deny", 1, 0, None])
    def test_sync_malformed_allow_fails_closed_and_records_denied_error(self, malformed_allow):
        journal = _FakeJournal()
        decision = GuardrailDecision(allow=malformed_allow, reasons=[GuardrailReason(code="oap.allowed")])
        mw = GuardrailMiddleware(self._guardrail_provider(decision), fail_closed=True)
        req = _make_tool_call_request("bash", call_id="c-sync-closed", context={"__run_journal": journal})
        handler = MagicMock()

        result = mw.wrap_tool_call(req, handler)

        handler.assert_not_called()
        assert result.status == "error"
        assert "oap.evaluator_error" in result.content
        outcome = pop_authorization_outcome(req.runtime.context, "c-sync-closed")
        assert outcome is not None
        assert outcome.decision == "denied"
        assert "oap.evaluator_error" in outcome.reason_codes
        assert len(journal.calls) == 1
        assert journal.calls[0]["action"] == "deny_tool_call"
        assert journal.calls[0]["changes"]["provider_error"] is True
        assert journal.calls[0]["changes"]["allow"] is False

    @pytest.mark.parametrize("malformed_allow", ["false", "deny", 1, 0, None])
    def test_async_malformed_allow_fails_closed_and_records_denied_error(self, malformed_allow):
        journal = _FakeJournal()
        decision = GuardrailDecision(allow=malformed_allow, reasons=[GuardrailReason(code="oap.allowed")])
        mw = GuardrailMiddleware(self._guardrail_provider(decision), fail_closed=True)
        req = _make_tool_call_request("bash", call_id="c-async-closed", context={"__run_journal": journal})
        handler = MagicMock()

        async def async_handler(r):
            return handler(r)

        result = asyncio.run(mw.awrap_tool_call(req, async_handler))

        handler.assert_not_called()
        assert result.status == "error"
        assert "oap.evaluator_error" in result.content
        outcome = pop_authorization_outcome(req.runtime.context, "c-async-closed")
        assert outcome is not None
        assert outcome.decision == "denied"
        assert "oap.evaluator_error" in outcome.reason_codes
        assert len(journal.calls) == 1
        assert journal.calls[0]["action"] == "deny_tool_call"
        assert journal.calls[0]["changes"]["provider_error"] is True
        assert journal.calls[0]["changes"]["allow"] is False

    @pytest.mark.parametrize("malformed_allow", ["false", "deny", 1, 0, None])
    def test_sync_malformed_allow_fail_open_records_provider_error(self, malformed_allow):
        journal = _FakeJournal()
        decision = GuardrailDecision(allow=malformed_allow, reasons=[GuardrailReason(code="oap.allowed")])
        mw = GuardrailMiddleware(self._guardrail_provider(decision), fail_closed=False)
        req = _make_tool_call_request("bash", call_id="c-sync-open", context={"__run_journal": journal})
        expected = MagicMock()
        handler = MagicMock(return_value=expected)

        result = mw.wrap_tool_call(req, handler)

        handler.assert_called_once_with(req)
        assert result is expected
        outcome = pop_authorization_outcome(req.runtime.context, "c-sync-open")
        assert outcome is not None
        assert outcome.decision == "allowed"
        assert "oap.evaluator_error" in outcome.reason_codes
        assert len(journal.calls) == 1
        assert journal.calls[0]["action"] == "allow_tool_call_after_provider_error"
        assert journal.calls[0]["changes"]["provider_error"] is True

    @pytest.mark.parametrize("malformed_allow", ["false", "deny", 1, 0, None])
    def test_async_malformed_allow_fail_open_records_provider_error(self, malformed_allow):
        journal = _FakeJournal()
        decision = GuardrailDecision(allow=malformed_allow, reasons=[GuardrailReason(code="oap.allowed")])
        mw = GuardrailMiddleware(self._guardrail_provider(decision), fail_closed=False)
        req = _make_tool_call_request("bash", call_id="c-async-open", context={"__run_journal": journal})
        expected = MagicMock()
        handler = MagicMock(return_value=expected)

        async def async_handler(r):
            return handler(r)

        result = asyncio.run(mw.awrap_tool_call(req, async_handler))

        handler.assert_called_once_with(req)
        assert result is expected
        outcome = pop_authorization_outcome(req.runtime.context, "c-async-open")
        assert outcome is not None
        assert outcome.decision == "allowed"
        assert "oap.evaluator_error" in outcome.reason_codes
        assert len(journal.calls) == 1
        assert journal.calls[0]["action"] == "allow_tool_call_after_provider_error"
        assert journal.calls[0]["changes"]["provider_error"] is True

    @pytest.mark.parametrize("invalid_return", [SimpleNamespace(allow=True), None])
    def test_sync_and_async_non_decision_return_fails_closed(self, invalid_return):
        mw = GuardrailMiddleware(self._guardrail_provider(invalid_return), fail_closed=True)

        sync_req = _make_tool_call_request("bash", call_id="c-non-dec-sync")
        sync_handler = MagicMock()
        sync_result = mw.wrap_tool_call(sync_req, sync_handler)
        sync_handler.assert_not_called()
        assert sync_result.status == "error"
        assert "oap.evaluator_error" in sync_result.content
        sync_outcome = pop_authorization_outcome(sync_req.runtime.context, "c-non-dec-sync")
        assert sync_outcome is not None and sync_outcome.decision == "denied"
        assert "oap.evaluator_error" in sync_outcome.reason_codes

        async_req = _make_tool_call_request("bash", call_id="c-non-dec-async")
        async_handler_mock = MagicMock()

        async def async_handler(r):
            return async_handler_mock(r)

        async_result = asyncio.run(mw.awrap_tool_call(async_req, async_handler))
        async_handler_mock.assert_not_called()
        assert async_result.status == "error"
        assert "oap.evaluator_error" in async_result.content
        async_outcome = pop_authorization_outcome(async_req.runtime.context, "c-non-dec-async")
        assert async_outcome is not None and async_outcome.decision == "denied"
        assert "oap.evaluator_error" in async_outcome.reason_codes

    @pytest.mark.parametrize("bad_decision", [AuthzDecision(allow="false"), AuthzDecision(allow="deny"), AuthzDecision(allow=1), AuthzDecision(allow=None), SimpleNamespace(allow=True)])
    def test_adapter_direct_evaluate_and_aevaluate_reject_malformed_authz_decision(self, bad_decision):
        adapter = GuardrailAuthorizationAdapter(self._authz_provider(bad_decision))
        gr = self._make_guardrail_request()

        with pytest.raises(TypeError):
            adapter.evaluate(gr)
        with pytest.raises(TypeError):
            asyncio.run(adapter.aevaluate(gr))

    @pytest.mark.parametrize("malformed_allow", ["false", "deny", 1, None])
    def test_middleware_with_adapter_malformed_authz_decision_fails_closed(self, malformed_allow):
        adapter = GuardrailAuthorizationAdapter(self._authz_provider(AuthzDecision(allow=malformed_allow, reasons=[AuthzReason(code="authz.allowed")])))
        mw = GuardrailMiddleware(adapter, fail_closed=True)

        sync_req = _make_tool_call_request("bash", call_id="c-adp-sync-closed")
        sync_handler = MagicMock()
        sync_result = mw.wrap_tool_call(sync_req, sync_handler)
        sync_handler.assert_not_called()
        assert sync_result.status == "error"
        assert "oap.evaluator_error" in sync_result.content
        sync_outcome = pop_authorization_outcome(sync_req.runtime.context, "c-adp-sync-closed")
        assert sync_outcome is not None and sync_outcome.decision == "denied"
        assert "oap.evaluator_error" in sync_outcome.reason_codes

        async_req = _make_tool_call_request("bash", call_id="c-adp-async-closed")
        async_handler_mock = MagicMock()

        async def async_handler(r):
            return async_handler_mock(r)

        async_result = asyncio.run(mw.awrap_tool_call(async_req, async_handler))
        async_handler_mock.assert_not_called()
        assert async_result.status == "error"
        assert "oap.evaluator_error" in async_result.content
        async_outcome = pop_authorization_outcome(async_req.runtime.context, "c-adp-async-closed")
        assert async_outcome is not None and async_outcome.decision == "denied"
        assert "oap.evaluator_error" in async_outcome.reason_codes

    @pytest.mark.parametrize("malformed_allow", ["false", "deny", 1, None])
    def test_middleware_with_adapter_malformed_authz_decision_fail_open(self, malformed_allow):
        adapter = GuardrailAuthorizationAdapter(self._authz_provider(AuthzDecision(allow=malformed_allow, reasons=[AuthzReason(code="authz.allowed")])))
        mw = GuardrailMiddleware(adapter, fail_closed=False)

        journal = _FakeJournal()
        sync_req = _make_tool_call_request("bash", call_id="c-adp-sync-open", context={"__run_journal": journal})
        expected = MagicMock()
        sync_handler = MagicMock(return_value=expected)
        assert mw.wrap_tool_call(sync_req, sync_handler) is expected
        sync_handler.assert_called_once_with(sync_req)
        sync_outcome = pop_authorization_outcome(sync_req.runtime.context, "c-adp-sync-open")
        assert sync_outcome is not None and "oap.evaluator_error" in sync_outcome.reason_codes
        assert journal.calls[-1]["changes"]["provider_error"] is True

        async_journal = _FakeJournal()
        async_req = _make_tool_call_request("bash", call_id="c-adp-async-open", context={"__run_journal": async_journal})
        async_expected = MagicMock()
        async_handler_mock = MagicMock(return_value=async_expected)

        async def async_handler(r):
            return async_handler_mock(r)

        assert asyncio.run(mw.awrap_tool_call(async_req, async_handler)) is async_expected
        async_handler_mock.assert_called_once_with(async_req)
        async_outcome = pop_authorization_outcome(async_req.runtime.context, "c-adp-async-open")
        assert async_outcome is not None and "oap.evaluator_error" in async_outcome.reason_codes
        assert async_journal.calls[-1]["changes"]["provider_error"] is True

    def test_real_bool_decisions_unaffected_direct_and_via_adapter(self):
        # Direct allow (sync + async)
        direct_allow_mw = GuardrailMiddleware(self._guardrail_provider(GuardrailDecision(allow=True, reasons=[GuardrailReason(code="oap.allowed")])))
        req_sync_allow = _make_tool_call_request("web_search", call_id="c-bool-sync-allow")
        expected = MagicMock()
        assert direct_allow_mw.wrap_tool_call(req_sync_allow, MagicMock(return_value=expected)) is expected
        outcome = pop_authorization_outcome(req_sync_allow.runtime.context, "c-bool-sync-allow")
        assert outcome is not None and outcome.decision == "allowed" and outcome.reason_codes == ("oap.allowed",)

        req_async_allow = _make_tool_call_request("web_search", call_id="c-bool-async-allow")

        async def async_allow_handler(_r):
            return expected

        assert asyncio.run(direct_allow_mw.awrap_tool_call(req_async_allow, async_allow_handler)) is expected
        outcome = pop_authorization_outcome(req_async_allow.runtime.context, "c-bool-async-allow")
        assert outcome is not None and outcome.decision == "allowed" and outcome.reason_codes == ("oap.allowed",)

        # Direct deny (sync + async)
        direct_deny_mw = GuardrailMiddleware(self._guardrail_provider(GuardrailDecision(allow=False, reasons=[GuardrailReason(code="oap.denied", message="blocked")])))
        req_sync_deny = _make_tool_call_request("bash", call_id="c-bool-sync-deny")
        res = direct_deny_mw.wrap_tool_call(req_sync_deny, MagicMock())
        assert res.status == "error" and "oap.denied" in res.content
        outcome = pop_authorization_outcome(req_sync_deny.runtime.context, "c-bool-sync-deny")
        assert outcome is not None and outcome.decision == "denied" and outcome.reason_codes == ("oap.denied",)

        # Adapter allow & deny (sync + async)
        adapter_allow_mw = GuardrailMiddleware(GuardrailAuthorizationAdapter(self._authz_provider(AuthzDecision(allow=True, reasons=[AuthzReason(code="authz.allowed")]))))
        req_adp_allow = _make_tool_call_request("web_search", call_id="c-adp-bool-allow")
        assert adapter_allow_mw.wrap_tool_call(req_adp_allow, MagicMock(return_value=expected)) is expected
        outcome = pop_authorization_outcome(req_adp_allow.runtime.context, "c-adp-bool-allow")
        assert outcome is not None and outcome.decision == "allowed" and outcome.reason_codes == ("authz.allowed",)

        adapter_deny_mw = GuardrailMiddleware(GuardrailAuthorizationAdapter(self._authz_provider(AuthzDecision(allow=False, reasons=[AuthzReason(code="authz.denied", message="nope")]))))
        req_adp_deny = _make_tool_call_request("bash", call_id="c-adp-bool-deny")

        async def async_deny_handler(_r):
            raise AssertionError("handler must not be called")

        res_adp = asyncio.run(adapter_deny_mw.awrap_tool_call(req_adp_deny, async_deny_handler))
        assert res_adp.status == "error" and "authz.denied" in res_adp.content
        outcome = pop_authorization_outcome(req_adp_deny.runtime.context, "c-adp-bool-deny")
        assert outcome is not None and outcome.decision == "denied" and outcome.reason_codes == ("authz.denied",)


class TestOAPGuardrailProviderAdapter:
    """Regression tests for APort's documented OAPGuardrailProvider (_ProviderResult)."""

    @staticmethod
    def _make_aport_types():
        class _Reason:
            __slots__ = ("code", "message")

            def __init__(self, code: str, message: str = ""):
                self.code = code
                self.message = message

        class _ProviderResult:
            __slots__ = ("allow", "reasons", "policy_id", "metadata")

            def __init__(self, allow, reasons=None, policy_id=None, metadata=None):
                self.allow = allow
                self.reasons = reasons if reasons is not None else []
                self.policy_id = policy_id
                self.metadata = metadata if metadata is not None else {}

        return _Reason, _ProviderResult

    @staticmethod
    def _make_aport_provider(result_or_factory, *, framework_kwarg: bool = False):
        def _init(self, framework: str = "generic"):
            self.framework = framework

        def _evaluate(self, request):
            return result_or_factory(request) if callable(result_or_factory) else result_or_factory

        async def _aevaluate(self, request):
            return _evaluate(self, request)

        attrs = {
            "__module__": "aport_guardrails.providers.generic",
            "name": "aport",
            "evaluate": _evaluate,
            "aevaluate": _aevaluate,
        }
        if framework_kwarg:
            attrs["__init__"] = _init
        cls = type("OAPGuardrailProvider", (), attrs)
        return cls

    def test_adapter_converts_allow_result_sync_and_async(self):
        from deerflow.guardrails.oap_adapter import OAPGuardrailProviderAdapter

        _Reason, _ProviderResult = self._make_aport_types()
        result = _ProviderResult(
            allow=True,
            reasons=[_Reason("oap.allowed", "permitted")],
            policy_id="system.command.execute",
            metadata={"enforcement_mode": "enforce"},
        )
        provider_cls = self._make_aport_provider(result)
        mw = GuardrailMiddleware(OAPGuardrailProviderAdapter(provider_cls()), fail_closed=True)

        req_sync = _make_tool_call_request("bash", call_id="c-aport-allow-sync")
        expected = MagicMock()
        assert mw.wrap_tool_call(req_sync, MagicMock(return_value=expected)) is expected
        outcome = pop_authorization_outcome(req_sync.runtime.context, "c-aport-allow-sync")
        assert outcome is not None and outcome.decision == "allowed"
        assert outcome.policy_id == "system.command.execute"
        assert outcome.reason_codes == ("oap.allowed",)

        req_async = _make_tool_call_request("bash", call_id="c-aport-allow-async")

        async def async_handler(_r):
            return expected

        assert asyncio.run(mw.awrap_tool_call(req_async, async_handler)) is expected
        outcome = pop_authorization_outcome(req_async.runtime.context, "c-aport-allow-async")
        assert outcome is not None and outcome.decision == "allowed"
        assert outcome.policy_id == "system.command.execute"

    def test_adapter_converts_deny_result_sync_and_async(self):
        from deerflow.guardrails.oap_adapter import OAPGuardrailProviderAdapter

        _Reason, _ProviderResult = self._make_aport_types()
        result = _ProviderResult(
            allow=False,
            reasons=[_Reason("oap.blocked_pattern", "Command contains blocked pattern: rm -rf")],
            policy_id="system.command.execute",
            metadata={"enforcement_mode": "enforce"},
        )
        provider_cls = self._make_aport_provider(result)
        mw = GuardrailMiddleware(OAPGuardrailProviderAdapter(provider_cls()), fail_closed=True)

        journal = _FakeJournal()
        req_sync = _make_tool_call_request("bash", call_id="c-aport-deny-sync", context={"__run_journal": journal})
        handler = MagicMock()
        res_sync = mw.wrap_tool_call(req_sync, handler)
        handler.assert_not_called()
        assert res_sync.status == "error"
        assert "oap.blocked_pattern" in res_sync.content
        assert "rm -rf" in res_sync.content
        outcome = pop_authorization_outcome(req_sync.runtime.context, "c-aport-deny-sync")
        assert outcome is not None and outcome.decision == "denied"
        assert outcome.policy_id == "system.command.execute"
        assert journal.calls[-1]["action"] == "deny_tool_call"
        assert journal.calls[-1]["changes"]["provider_error"] is False

        req_async = _make_tool_call_request("bash", call_id="c-aport-deny-async")

        async def async_handler(_r):
            raise AssertionError("handler must not be called")

        res_async = asyncio.run(mw.awrap_tool_call(req_async, async_handler))
        assert res_async.status == "error"
        assert "oap.blocked_pattern" in res_async.content

    @pytest.mark.parametrize("malformed_allow", ["false", "deny", 1, 0, None])
    def test_adapter_retains_strict_bool_validation(self, malformed_allow):
        from deerflow.guardrails.oap_adapter import OAPGuardrailProviderAdapter

        _Reason, _ProviderResult = self._make_aport_types()
        provider = self._make_aport_provider(_ProviderResult(allow=malformed_allow, reasons=[_Reason("oap.allowed")]))()
        adapter = OAPGuardrailProviderAdapter(provider)
        gr = GuardrailRequest(tool_name="bash", tool_input={}, tool_call_id="c-aport-bad")

        with pytest.raises(TypeError):
            adapter.evaluate(gr)
        with pytest.raises(TypeError):
            asyncio.run(adapter.aevaluate(gr))

        mw_closed = GuardrailMiddleware(adapter, fail_closed=True)
        req_closed = _make_tool_call_request("bash", call_id="c-aport-bad-closed")
        handler = MagicMock()
        res = mw_closed.wrap_tool_call(req_closed, handler)
        handler.assert_not_called()
        assert res.status == "error" and "oap.evaluator_error" in res.content

        journal = _FakeJournal()
        mw_open = GuardrailMiddleware(adapter, fail_closed=False)
        req_open = _make_tool_call_request("bash", call_id="c-aport-bad-open", context={"__run_journal": journal})
        expected = MagicMock()
        assert mw_open.wrap_tool_call(req_open, MagicMock(return_value=expected)) is expected
        assert journal.calls[-1]["changes"]["provider_error"] is True

    @pytest.mark.parametrize("bad_result", [SimpleNamespace(allow=True), None])
    def test_adapter_rejects_non_oap_result_objects(self, bad_result):
        from deerflow.guardrails.oap_adapter import OAPGuardrailProviderAdapter

        adapter = OAPGuardrailProviderAdapter(self._make_aport_provider(bad_result)())
        gr = GuardrailRequest(tool_name="bash", tool_input={}, tool_call_id="c-aport-non-oap")

        with pytest.raises(TypeError):
            adapter.evaluate(gr)
        with pytest.raises(TypeError):
            asyncio.run(adapter.aevaluate(gr))

    def test_guardrail_middleware_auto_wraps_direct_aport_provider(self):
        from deerflow.guardrails.oap_adapter import OAPGuardrailProviderAdapter

        _Reason, _ProviderResult = self._make_aport_types()
        aport_instance = self._make_aport_provider(_ProviderResult(allow=True, reasons=[_Reason("oap.allowed")], policy_id="p1"))()
        mw = GuardrailMiddleware(aport_instance, fail_closed=True)
        assert isinstance(mw.provider, OAPGuardrailProviderAdapter)

        expected = MagicMock()
        assert mw.wrap_tool_call(_make_tool_call_request("bash", call_id="c-auto-sync"), MagicMock(return_value=expected)) is expected

        async def async_handler(_r):
            return expected

        assert asyncio.run(mw.awrap_tool_call(_make_tool_call_request("bash", call_id="c-auto-async"), async_handler)) is expected

    @pytest.mark.parametrize("builder_name", ["build_lead_runtime_middlewares", "build_subagent_runtime_middlewares"])
    def test_config_wiring_wraps_documented_aport_provider(self, monkeypatch, builder_name):
        from deerflow.agents.middlewares import tool_error_handling_middleware as middleware_module
        from deerflow.config.app_config import AppConfig
        from deerflow.config.guardrails_config import GuardrailProviderConfig, GuardrailsConfig
        from deerflow.config.sandbox_config import SandboxConfig
        from deerflow.guardrails.oap_adapter import APORT_OAP_PROVIDER_USE, OAPGuardrailProviderAdapter

        _Reason, _ProviderResult = self._make_aport_types()
        current = {"result": _ProviderResult(allow=True, reasons=[_Reason("oap.allowed")], policy_id="aport.policy")}
        fake_cls = self._make_aport_provider(lambda _req: current["result"], framework_kwarg=True)
        monkeypatch.setattr("deerflow.reflection.resolve_variable", lambda path: fake_cls if path == APORT_OAP_PROVIDER_USE else None)

        config = AppConfig(
            models=[],
            sandbox=SandboxConfig(use="test"),
            guardrails=GuardrailsConfig(
                enabled=True,
                fail_closed=True,
                provider=GuardrailProviderConfig(use=APORT_OAP_PROVIDER_USE),
            ),
        )
        builder = getattr(middleware_module, builder_name)
        middlewares = builder(app_config=config)
        guardrail_mw = next(m for m in middlewares if isinstance(m, GuardrailMiddleware))
        assert isinstance(guardrail_mw.provider, OAPGuardrailProviderAdapter)

        expected = MagicMock()
        assert guardrail_mw.wrap_tool_call(_make_tool_call_request("bash", call_id="c-cfg-allow"), MagicMock(return_value=expected)) is expected

        async def async_allow(_r):
            return expected

        assert asyncio.run(guardrail_mw.awrap_tool_call(_make_tool_call_request("bash", call_id="c-cfg-allow-a"), async_allow)) is expected

        current["result"] = _ProviderResult(allow=False, reasons=[_Reason("oap.denied", "blocked")], policy_id="aport.policy")
        denied = guardrail_mw.wrap_tool_call(_make_tool_call_request("bash", call_id="c-cfg-deny"), MagicMock())
        assert denied.status == "error" and "oap.denied" in denied.content

        current["result"] = _ProviderResult(allow="false", reasons=[_Reason("oap.allowed")], policy_id="aport.policy")
        blocked = guardrail_mw.wrap_tool_call(_make_tool_call_request("bash", call_id="c-cfg-bad"), MagicMock())
        assert blocked.status == "error" and "oap.evaluator_error" in blocked.content
