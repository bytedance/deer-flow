"""Middlewares describe their own behaviour-affecting parameters.

Two runs that used different limits are different runs. Reconstructing that
from outside means reading private attributes and guessing which ones matter;
each middleware declares it instead.
"""

import importlib
from types import SimpleNamespace

import pytest
from deerflow_extension_api import ReleasePolicyProvider, canonical_hash, canonical_json, collect_release_policies
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult


def test_canonical_json_is_key_order_independent():
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})


def test_canonical_json_is_stable_across_processes_for_nested_values():
    assert canonical_json({"a": [1, {"d": 4, "c": 3}]}) == '{"a":[1,{"c":3,"d":4}]}'


def test_canonical_hash_differs_when_a_value_differs():
    assert canonical_hash({"limit": 5}) != canonical_hash({"limit": 6})


def test_canonical_json_rejects_unserialisable_values_loudly():
    with pytest.raises(TypeError):
        canonical_json({"f": object()})


def test_collect_skips_middlewares_that_declare_nothing():
    class Silent:
        pass

    class Declaring:
        def release_policy_parameters(self):
            return {"limit": 3}

    assert collect_release_policies([Silent(), Declaring()]) == {"Declaring": {"limit": 3}}


def test_collect_survives_a_middleware_whose_declaration_raises():
    class Broken:
        def release_policy_parameters(self):
            raise RuntimeError("boom")

    class Fine:
        def release_policy_parameters(self):
            return {"ok": True}

    result = collect_release_policies([Broken(), Fine()])
    assert result["Fine"] == {"ok": True}
    assert result["Broken"] == {"error": "RuntimeError"}


def test_collect_survives_two_middlewares_of_the_same_class():
    """A second instance of the same class must not overwrite the first."""

    class Declaring:
        def __init__(self, limit):
            self._limit = limit

        def release_policy_parameters(self):
            return {"limit": self._limit}

    result = collect_release_policies([Declaring(1), Declaring(2)])
    assert result == {"Declaring": {"limit": 1}, "Declaring#2": {"limit": 2}}


def test_collect_unwraps_an_isolation_style_wrapper():
    """A contributed middleware reaches the stack behind a duck-typed ``.inner``
    wrapper; describing the wrapper instead of the real middleware would
    collapse every extension contribution into one shared, empty entry."""

    class Wrapped:
        def release_policy_parameters(self):
            return {"limit": 3}

    class Wrapper:
        def __init__(self, inner):
            self.inner = inner

    assert collect_release_policies([Wrapper(Wrapped())]) == {"Wrapped": {"limit": 3}}


def test_protocol_is_runtime_checkable():
    class Declaring:
        def release_policy_parameters(self):
            return {}

    assert isinstance(Declaring(), ReleasePolicyProvider)


class _StaticChatModel(BaseChatModel):
    """Minimal real ``BaseChatModel`` that never calls a provider.

    Mirrors the construction-time stand-in already used by
    ``test_summarization_middleware.py``'s ``_StaticChatModel``: summarization
    middleware construction needs a model object, but no API key or network
    access, so a real (non-string) ``BaseChatModel`` subclass sidesteps
    ``langchain``'s ``init_chat_model`` entirely.
    """

    text: str = "ok"

    @property
    def _llm_type(self) -> str:
        return "static-test-chat-model"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.text))])


def _make_loop_detection_middleware():
    from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware

    return LoopDetectionMiddleware()


def test_loop_result_aware_policy_changes_release_identity():
    policies = collect_release_policies([_make_loop_detection_middleware()])
    parameters = policies["LoopDetectionMiddleware"]
    assert parameters["repetition_key"] == "call_and_result_v3"
    assert parameters["read_prediction"] == "refresh_after_successful_write"
    assert parameters["frequency_action"] == "observe_only"
    legacy = {"LoopDetectionMiddleware": {**parameters, "repetition_key": "call_and_result_v2"}}
    assert canonical_hash(policies) != canonical_hash(legacy)


def _make_subagent_limit_middleware():
    from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware

    return SubagentLimitMiddleware(max_concurrent=2, max_total=6)


def _make_lead_agent_turn_limit_middleware(max_turns=50):
    from deerflow.agents.middlewares.turn_budget_middleware import LeadAgentTurnLimitMiddleware

    return LeadAgentTurnLimitMiddleware(max_turns=max_turns)


def test_lead_agent_turn_limit_changes_release_policy():
    one = collect_release_policies([_make_lead_agent_turn_limit_middleware(1)])
    fifty = collect_release_policies([_make_lead_agent_turn_limit_middleware(50)])

    assert one == {"LeadAgentTurnLimitMiddleware": {"max_turns": 1}}
    assert fifty == {"LeadAgentTurnLimitMiddleware": {"max_turns": 50}}


def _make_terminal_response_middleware():
    from deerflow.agents.middlewares.terminal_response_middleware import TerminalResponseMiddleware

    return TerminalResponseMiddleware()


def _make_llm_error_handling_middleware():
    from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig

    return LLMErrorHandlingMiddleware(app_config=AppConfig(sandbox=SandboxConfig(use="test")))


def _make_model_length_finish_reason_middleware():
    from deerflow.agents.middlewares.model_length_finish_reason_middleware import ModelLengthFinishReasonMiddleware

    return ModelLengthFinishReasonMiddleware()


def _make_todo_middleware():
    from deerflow.agents.middlewares.todo_middleware import TodoMiddleware

    return TodoMiddleware()


def _make_token_budget_middleware():
    from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
    from deerflow.config.token_budget_config import TokenBudgetConfig

    return TokenBudgetMiddleware(config=TokenBudgetConfig())


def _make_deferred_tool_filter_middleware():
    from deerflow.agents.middlewares.deferred_tool_filter_middleware import DeferredToolFilterMiddleware

    return DeferredToolFilterMiddleware(deferred_names=frozenset({"tool_b", "tool_a"}), catalog_hash="catalog-1")


def _make_safety_finish_reason_middleware():
    from deerflow.agents.middlewares.safety_finish_reason_middleware import SafetyFinishReasonMiddleware

    return SafetyFinishReasonMiddleware()


def _make_summarization_middleware():
    from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware

    return DeerFlowSummarizationMiddleware(
        model=_StaticChatModel(),
        trigger=("messages", 4),
        keep=("messages", 2),
        token_counter=len,
    )


def _make_durable_context_middleware():
    from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware

    return DurableContextMiddleware()


def _make_tool_output_budget_middleware():
    from deerflow.agents.middlewares.tool_output_budget_middleware import ToolOutputBudgetMiddleware

    return ToolOutputBudgetMiddleware()


def _make_skill_activation_middleware():
    from deerflow.agents.middlewares.skill_activation_middleware import SkillActivationMiddleware

    return SkillActivationMiddleware(available_skills={"skill-b", "skill-a"}, slash_source_owner_token="test-owner-token")


def _make_system_message_coalescing_middleware():
    from deerflow.agents.middlewares.system_message_coalescing_middleware import SystemMessageCoalescingMiddleware

    return SystemMessageCoalescingMiddleware()


def _make_context_usage_middleware():
    from deerflow.agents.middlewares.context_usage_middleware import ContextUsageMiddleware

    return ContextUsageMiddleware(model_name="test-model", context_window=1000)


def _make_context_budget_middleware():
    from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware

    return ContextBudgetMiddleware(32_768, output_reserve_tokens=2_048)


def _make_dynamic_context_middleware():
    from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware

    return DynamicContextMiddleware(memory_enabled=False)


def _make_subagent_date_context_middleware():
    from deerflow.agents.middlewares.dynamic_context_middleware import SubagentDateContextMiddleware

    return SubagentDateContextMiddleware()


def _make_harness_guard_middleware():
    from deerflow.agents.middlewares.harness_guard_middleware import HarnessGuardMiddleware

    return HarnessGuardMiddleware()


def _make_tool_progress_middleware():
    from deerflow.agents.middlewares.tool_progress_middleware import ToolProgressMiddleware

    return ToolProgressMiddleware()


# Single source of truth for "which middlewares declare a release policy" so
# the existence check and the construct-call-hash check below can never drift
# apart into two separately-maintained middleware lists. Every entry here is
# constructible with the minimum arguments needed for a valid instance; if a
# future addition genuinely cannot be constructed in a unit test, keep its
# entry and mark it with `pytest.param(..., marks=pytest.mark.skip(reason=...))`
# instead of dropping it — a documented gap beats an invisible one.
_MIDDLEWARE_DECLARATIONS = [
    ("deerflow.agents.middlewares.loop_detection_middleware", "LoopDetectionMiddleware", _make_loop_detection_middleware),
    ("deerflow.agents.middlewares.subagent_limit_middleware", "SubagentLimitMiddleware", _make_subagent_limit_middleware),
    ("deerflow.agents.middlewares.turn_budget_middleware", "LeadAgentTurnLimitMiddleware", _make_lead_agent_turn_limit_middleware),
    ("deerflow.agents.middlewares.terminal_response_middleware", "TerminalResponseMiddleware", _make_terminal_response_middleware),
    ("deerflow.agents.middlewares.llm_error_handling_middleware", "LLMErrorHandlingMiddleware", _make_llm_error_handling_middleware),
    ("deerflow.agents.middlewares.context_budget_middleware", "ContextBudgetMiddleware", _make_context_budget_middleware),
    (
        "deerflow.agents.middlewares.model_length_finish_reason_middleware",
        "ModelLengthFinishReasonMiddleware",
        _make_model_length_finish_reason_middleware,
    ),
    # DeerFlow's own subclass, not the LangChain base class re-exported into
    # this module under the same import path (TodoListMiddleware).
    ("deerflow.agents.middlewares.todo_middleware", "TodoMiddleware", _make_todo_middleware),
    ("deerflow.agents.middlewares.token_budget_middleware", "TokenBudgetMiddleware", _make_token_budget_middleware),
    ("deerflow.agents.middlewares.deferred_tool_filter_middleware", "DeferredToolFilterMiddleware", _make_deferred_tool_filter_middleware),
    ("deerflow.agents.middlewares.safety_finish_reason_middleware", "SafetyFinishReasonMiddleware", _make_safety_finish_reason_middleware),
    ("deerflow.agents.middlewares.summarization_middleware", "DeerFlowSummarizationMiddleware", _make_summarization_middleware),
    ("deerflow.agents.middlewares.durable_context_middleware", "DurableContextMiddleware", _make_durable_context_middleware),
    ("deerflow.agents.middlewares.tool_output_budget_middleware", "ToolOutputBudgetMiddleware", _make_tool_output_budget_middleware),
    ("deerflow.agents.middlewares.skill_activation_middleware", "SkillActivationMiddleware", _make_skill_activation_middleware),
    ("deerflow.agents.middlewares.system_message_coalescing_middleware", "SystemMessageCoalescingMiddleware", _make_system_message_coalescing_middleware),
    ("deerflow.agents.middlewares.context_usage_middleware", "ContextUsageMiddleware", _make_context_usage_middleware),
    # The date middlewares declare the effective timezone the injected
    # <current_date> follows, so differently-anchored deployments fingerprint
    # differently.
    ("deerflow.agents.middlewares.dynamic_context_middleware", "DynamicContextMiddleware", _make_dynamic_context_middleware),
    ("deerflow.agents.middlewares.dynamic_context_middleware", "SubagentDateContextMiddleware", _make_subagent_date_context_middleware),
    ("deerflow.agents.middlewares.harness_guard_middleware", "HarnessGuardMiddleware", _make_harness_guard_middleware),
    ("deerflow.agents.middlewares.tool_progress_middleware", "ToolProgressMiddleware", _make_tool_progress_middleware),
]


@pytest.mark.parametrize("import_path,class_name,make_instance", _MIDDLEWARE_DECLARATIONS)
def test_middleware_declares_release_policy_parameters(import_path, class_name, make_instance):
    cls = getattr(importlib.import_module(import_path), class_name)
    assert hasattr(cls, "release_policy_parameters"), f"{class_name} must declare its behaviour policy"


@pytest.mark.parametrize("import_path,class_name,make_instance", _MIDDLEWARE_DECLARATIONS)
def test_middleware_release_policy_parameters_are_canonically_serialisable(import_path, class_name, make_instance):
    """A declaration that cannot be hashed is not usable as release identity.

    Unlike ``test_middleware_declares_release_policy_parameters`` above (which
    only checks the method exists), this constructs a real instance and calls
    it for real. A set-typed or model-typed field added to any declaration
    later would raise ``TypeError`` here — a bare ``hasattr`` check would stay
    green while the identity mechanism this slice exists to provide breaks
    silently.
    """
    cls = getattr(importlib.import_module(import_path), class_name)
    middleware = make_instance()
    assert isinstance(middleware, cls)
    params = middleware.release_policy_parameters()
    assert isinstance(params, dict)
    canonical_hash(params)


def _middleware_descriptor(middleware):
    from deerflow.agents.assembly_descriptor import build_assembly_descriptor

    return build_assembly_descriptor(
        namespace="test",
        agent_name="continuity",
        requested_model="static",
        effective_model="static",
        model_config=SimpleNamespace(),
        thinking_enabled=False,
        reasoning_effort=None,
        rendered_base_prompt="same prompt",
        tools=[],
        middlewares=[middleware],
        deferred_names=frozenset(),
        enabled_skills=[],
        effective_policies={},
    )


def _middleware_fingerprint(middleware):
    return _middleware_descriptor(middleware).fingerprint


@pytest.mark.parametrize("check", ["version", "syntax", "candidate-depth"])
def test_single_str_replace_locked_checks_change_run_policy_version(check, monkeypatch):
    from deerflow.agents.middlewares.harness_guard_middleware import HarnessGuardMiddleware
    from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware
    from deerflow.config.harness_guard_config import HarnessGuardConfig
    from deerflow.runtime.assembly_evidence import project_assembly_evidence

    if check == "version":
        current = ReadBeforeWriteMiddleware()
        previous = ReadBeforeWriteMiddleware()
        params = previous.release_policy_parameters()
        assert params.pop("single_str_replace_version_check") == "locked_snapshot"
        monkeypatch.setattr(previous, "release_policy_parameters", lambda: params)
        explicit_reader = ReadBeforeWriteMiddleware(content_reader=lambda runtime, path: "")
        assert explicit_reader.release_policy_parameters()["single_str_replace_version_check"] == "preflight"
    else:
        config = HarnessGuardConfig(write_verify_syntax=True)
        current = HarnessGuardMiddleware(config)
        previous = HarnessGuardMiddleware(config)
        params = current.release_policy_parameters()
        assert params == {
            "config": config.model_dump(mode="python"),
            "single_str_replace_syntax_check": {
                "source": "locked_snapshot",
                "on_source_recursion_error": "allow_edit",
                "on_candidate_recursion_error": "allow_edit",
            },
        }
        if check == "candidate-depth":
            del params["single_str_replace_syntax_check"]["on_candidate_recursion_error"]
        else:
            del params["single_str_replace_syntax_check"]
        monkeypatch.setattr(previous, "release_policy_parameters", lambda: params)

    before = project_assembly_evidence(_middleware_descriptor(previous), thread_id="thread", run_id="run")
    after = project_assembly_evidence(_middleware_descriptor(current), thread_id="thread", run_id="run")
    assert before["policy_version"] != after["policy_version"]


@pytest.mark.parametrize("factory", [_make_context_budget_middleware, _make_llm_error_handling_middleware])
def test_context_trim_policy_changes_assembly_identity(factory, monkeypatch):
    current = factory()
    previous = factory()
    previous_params = previous.release_policy_parameters()
    assert previous_params.pop("context_trim_policy") == "preserve_injected_context_v1"
    monkeypatch.setattr(previous, "release_policy_parameters", lambda: previous_params)
    assert _middleware_fingerprint(current) != _middleware_fingerprint(previous)


def test_budget_search_changes_only_the_context_budget_policy(monkeypatch):
    current = _make_context_budget_middleware()
    previous = _make_context_budget_middleware()
    previous_params = previous.release_policy_parameters()
    assert previous_params.pop("context_budget_search") == "first_fit_v1"
    monkeypatch.setattr(previous, "release_policy_parameters", lambda: previous_params)
    assert _middleware_fingerprint(current) != _middleware_fingerprint(previous)
    assert "context_budget_search" not in _make_llm_error_handling_middleware().release_policy_parameters()


def test_todo_hard_stop_policy_changes_assembly_identity(monkeypatch):
    from deerflow.agents.middlewares.todo_middleware import TodoMiddleware

    current = TodoMiddleware()
    previous = TodoMiddleware()
    previous_params = previous.release_policy_parameters()
    assert previous_params["completion_reminder_hard_stop_reasons"] == ["loop_capped", "token_capped", "safety_capped", "model_length_capped", "model_stream_interrupted"]
    previous_params["completion_reminder_hard_stop_reasons"] = ["loop_capped", "token_capped"]
    assert previous_params.pop("skip_completion_reminder_on_safety_cap") is True
    monkeypatch.setattr(previous, "release_policy_parameters", lambda: previous_params)
    assert _middleware_fingerprint(current) != _middleware_fingerprint(previous)


def test_context_usage_policy_covers_the_persisted_snapshot_identity():
    params = _make_context_usage_middleware().release_policy_parameters()

    assert params["model_name"] == "test-model"
    assert params["context_window"] == 1000
    assert str(params["token_counter"]).endswith("count_tokens_approximately")


def test_overflow_retry_budget_changes_assembly_identity(monkeypatch):
    current = _make_llm_error_handling_middleware()
    previous = _make_llm_error_handling_middleware()
    previous_params = previous.release_policy_parameters()
    assert previous_params.pop("overflow_retry_budget") == "provider_scaled_v1"
    monkeypatch.setattr(previous, "release_policy_parameters", lambda: previous_params)
    assert _middleware_fingerprint(current) != _middleware_fingerprint(previous)


def test_todo_completion_reminder_template_changes_assembly_identity(monkeypatch):
    """Model-visible reminder text belongs in the assembly fingerprint.

    The template is hashed with an empty item list, so per-run todo content
    stays out while a wording change still changes the descriptor.
    """
    from deerflow_extension_api import canonical_hash

    from deerflow.agents.middlewares import todo_middleware
    from deerflow.agents.middlewares.todo_middleware import TodoMiddleware

    baseline_params = TodoMiddleware().release_policy_parameters()
    assert baseline_params["completion_reminder_template_hash"] == canonical_hash(todo_middleware._format_completion_reminder([]))
    baseline = _middleware_fingerprint(TodoMiddleware())

    monkeypatch.setattr(todo_middleware, "_format_completion_reminder", lambda _todos: "<system_reminder>changed</system_reminder>")

    assert _middleware_fingerprint(TodoMiddleware()) != baseline


def test_todo_reminder_template_changes_assembly_identity(monkeypatch):
    """Model-visible persisted reminder text belongs in the assembly fingerprint.

    The edited / truncated / cleared templates are hashed with an empty item
    list, so per-run todo content stays out while a wording change still
    changes the descriptor.
    """
    from deerflow_extension_api import canonical_hash

    from deerflow.agents.middlewares import todo_middleware
    from deerflow.agents.middlewares.todo_middleware import TodoMiddleware

    baseline_params = TodoMiddleware().release_policy_parameters()
    assert baseline_params["todo_reminder_template_hash"] == canonical_hash(
        "\n".join(
            (
                todo_middleware._build_todo_reminder("", edited_after_write=True).content,
                todo_middleware._build_todo_reminder("", edited_after_write=False).content,
                todo_middleware._build_todo_cleared_notice().content,
            )
        )
    )
    baseline = _middleware_fingerprint(TodoMiddleware())

    monkeypatch.setattr(todo_middleware, "_TODO_REMINDER_FOOTER", "changed footer")

    assert _middleware_fingerprint(TodoMiddleware()) != baseline


def test_safety_text_only_stop_policy_changes_assembly_identity(monkeypatch):
    current = _make_safety_finish_reason_middleware()
    previous = _make_safety_finish_reason_middleware()
    previous_params = previous.release_policy_parameters()
    assert previous_params.pop("mark_text_only_termination") is True
    monkeypatch.setattr(previous, "release_policy_parameters", lambda: previous_params)
    assert _middleware_fingerprint(current) != _middleware_fingerprint(previous)


def test_compaction_reference_retention_changes_assembly_identity(monkeypatch):
    current = _make_summarization_middleware()
    previous = _make_summarization_middleware()
    previous_params = previous.release_policy_parameters()
    assert previous_params.pop("preserve_current_request_references") is True
    monkeypatch.setattr(previous, "release_policy_parameters", lambda: previous_params)
    assert _middleware_fingerprint(current) != _middleware_fingerprint(previous)


def test_counting_replayed_reasoning_changes_assembly_identity():
    from langchain_core.messages.utils import count_tokens_approximately

    from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware
    from deerflow.models.patched_mimo import PatchedChatMiMo

    model = PatchedChatMiMo(model="test-model", api_key="dummy")
    current = DeerFlowSummarizationMiddleware(model=model)
    # Passing the default counter explicitly reproduces the pre-replay policy.
    previous = DeerFlowSummarizationMiddleware(model=model, token_counter=count_tokens_approximately)

    assert _middleware_fingerprint(current) != _middleware_fingerprint(previous)
    assert _middleware_fingerprint(current) == _middleware_fingerprint(DeerFlowSummarizationMiddleware(model=model.bind()))


def _continuity_summarizer(config):
    from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware

    return DeerFlowSummarizationMiddleware(model=_StaticChatModel(), trigger=("messages", 4), keep=("messages", 2), task_continuity_config=config)


@pytest.mark.parametrize("field,value", [("enabled", False), ("max_batches", 1), ("max_records_per_batch", 1), ("max_record_chars", 1000)])
def test_each_continuity_policy_field_changes_assembly_identity(field, value):
    from deerflow.config.task_continuity_config import TaskContinuityConfig

    original = _continuity_summarizer(TaskContinuityConfig(enabled=True))
    changed = _continuity_summarizer(TaskContinuityConfig(**{"enabled": True, field: value}))
    assert original.release_policy_parameters() != changed.release_policy_parameters()
    assert _middleware_fingerprint(original) != _middleware_fingerprint(changed)


def test_disabled_continuity_retention_does_not_change_assembly_identity():
    from deerflow.config.task_continuity_config import TaskContinuityConfig

    omitted = _continuity_summarizer(None)
    disabled = _continuity_summarizer(TaskContinuityConfig(enabled=False, max_batches=1, max_records_per_batch=1, max_record_chars=1000))
    assert omitted.release_policy_parameters() == disabled.release_policy_parameters()
    assert _middleware_fingerprint(omitted) == _middleware_fingerprint(disabled)


@pytest.mark.parametrize("kwargs", [{"inject_tool_artifacts": False}, {"task_continuity_enabled": True}, {"skills_container_path": "/other-skills"}, {"skill_file_read_tool_names": ["custom_read"]}])
def test_durable_context_behavior_changes_assembly_identity(kwargs):
    from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware

    original = DurableContextMiddleware()
    changed = DurableContextMiddleware(**kwargs)
    assert _middleware_fingerprint(original) != _middleware_fingerprint(changed)


def test_equivalent_durable_context_configuration_has_identical_identity():
    from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware

    first = DurableContextMiddleware(skills_container_path="/skills/./", skill_file_read_tool_names=["read_b", "read_a", "read_a"])
    second = DurableContextMiddleware(skills_container_path="/skills", skill_file_read_tool_names=["read_a", "read_b"])
    assert _middleware_fingerprint(first) == _middleware_fingerprint(second)


def test_harness_guard_policy_is_declared_not_probed():
    from deerflow.agents.assembly_descriptor import describe_middleware
    from deerflow.agents.middlewares.harness_guard_middleware import HarnessGuardMiddleware
    from deerflow.config.harness_guard_config import HarnessGuardConfig

    default_guard = HarnessGuardMiddleware()
    explicit_default = HarnessGuardMiddleware(HarnessGuardConfig())
    expected = default_guard.release_policy_parameters()
    assert expected["config"] == HarnessGuardConfig().model_dump(mode="python")

    assert collect_release_policies([default_guard]) == {"HarnessGuardMiddleware": expected}
    descriptor = describe_middleware(default_guard)
    assert descriptor.policy_parameters == expected
    assert "probed" not in descriptor.policy_parameters
    assert _middleware_fingerprint(default_guard) == _middleware_fingerprint(explicit_default)


@pytest.mark.parametrize(
    "field,value",
    [
        ("enabled", False),
        ("write_verify_syntax", True),
        ("block_on_syntax_error", False),
        ("targeted_hints_enabled", False),
        ("max_repeated_error_signatures", 5),
        ("detect_alternating_loops", False),
        ("max_loop_history", 10),
        ("max_tracked_scopes", 500),
    ],
)
def test_each_harness_guard_policy_field_changes_assembly_identity(field, value):
    from deerflow.agents.middlewares.harness_guard_middleware import HarnessGuardMiddleware
    from deerflow.config.harness_guard_config import HarnessGuardConfig

    original = HarnessGuardMiddleware(HarnessGuardConfig())
    changed = HarnessGuardMiddleware(HarnessGuardConfig(**{field: value}))
    assert original.release_policy_parameters() != changed.release_policy_parameters()
    assert _middleware_fingerprint(original) != _middleware_fingerprint(changed)


def test_tool_progress_policy_is_declared_not_probed():
    from deerflow.agents.assembly_descriptor import describe_middleware
    from deerflow.agents.middlewares.tool_progress_middleware import ToolProgressMiddleware
    from deerflow.config.tool_progress_config import ToolProgressConfig

    default_progress = ToolProgressMiddleware()
    explicit_default = ToolProgressMiddleware.from_config(ToolProgressConfig())
    expected = {
        "stagnation_threshold": 3,
        "warn_escalation_count": 2,
        "inject_assessment": True,
        "jaccard_threshold": 0.8,
        "min_words": 10,
        "exempt_tools": ["ask_clarification", "computer_observe", "present_files", "task", "write_todos"],
        "max_tracked_threads": 100,
    }

    assert collect_release_policies([default_progress]) == {"ToolProgressMiddleware": expected}
    descriptor = describe_middleware(default_progress)
    assert descriptor.policy_parameters == expected
    assert "probed" not in descriptor.policy_parameters
    assert _middleware_fingerprint(default_progress) == _middleware_fingerprint(explicit_default)

    first = ToolProgressMiddleware.from_config(ToolProgressConfig(exempt_tools={"b", "a"}))
    second = ToolProgressMiddleware.from_config(ToolProgressConfig(exempt_tools={"a", "b"}))
    assert first.release_policy_parameters()["exempt_tools"] == ["a", "b"]
    assert second.release_policy_parameters()["exempt_tools"] == ["a", "b"]
    assert _middleware_fingerprint(first) == _middleware_fingerprint(second)


@pytest.mark.parametrize(
    "field,value",
    [
        ("stagnation_threshold", 5),
        ("warn_escalation_count", 3),
        ("inject_assessment", False),
        ("jaccard_similarity_threshold", 0.6),
        ("min_word_count_for_similarity", 20),
        ("exempt_tools", {"task"}),
        ("max_tracked_threads", 200),
    ],
)
def test_each_tool_progress_policy_field_changes_assembly_identity(field, value):
    from deerflow.agents.middlewares.tool_progress_middleware import ToolProgressMiddleware
    from deerflow.config.tool_progress_config import ToolProgressConfig

    original = ToolProgressMiddleware.from_config(ToolProgressConfig())
    changed = ToolProgressMiddleware.from_config(ToolProgressConfig(**{field: value}))
    assert original.release_policy_parameters() != changed.release_policy_parameters()
    assert _middleware_fingerprint(original) != _middleware_fingerprint(changed)
