"""Tests for the extension contract surface.

The contracts carry two compatibility promises that are easy to break by
accident and impossible to catch at runtime later: every Protocol method has a
default implementation, and every optional dataclass field has a default. Both
are asserted here.
"""

from __future__ import annotations

import asyncio

import pytest
from deerflow_extension_api import (
    API_VERSION,
    AgentScope,
    CapabilityLookup,
    CapabilityUnavailableError,
    ExtensionData,
    ExtensionRegistry,
    ExtensionRuntimeDeps,
    HostPolicySnapshot,
    InvalidRunEvidenceCursor,
    MiddlewarePlacement,
    Placement,
    RunEventPage,
    RunEventStoreRegistry,
    RunEvidenceReader,
    RunPage,
    SystemModelCallObserver,
    SystemModelRequest,
    SystemModelResult,
    SystemOperationKind,
    TaskInfo,
    lookup_capability,
    require_capability,
)
from deerflow_extension_api.runtime_bridge import (
    EXTENSION_TASK_STORE_KEY,
    task_store_from_runtime,
)


def test_placement_members_cover_both_axes():
    assert Placement.MODEL_LOGICAL.value == "model_logical"
    assert Placement.MODEL_PHYSICAL.value == "model_physical"
    assert Placement.TOOL_VISIBLE.value == "tool_visible"
    assert Placement.TOOL_RAW.value == "tool_raw"
    assert Placement.STANDARD.value == "standard"


def test_middleware_placement_defaults():
    p = MiddlewarePlacement(middleware=object(), placement=Placement.STANDARD)
    assert p.scope is AgentScope.BOTH
    assert p.order == 0


@pytest.mark.parametrize(
    "cls",
    [HostPolicySnapshot, ExtensionRuntimeDeps, TaskInfo, SystemModelRequest, SystemModelResult],
)
def test_additive_dataclasses_are_constructible_with_required_fields_only(cls):
    """Fields added later must carry defaults, or old extensions break on upgrade.

    HostPolicySnapshot and the two system-call snapshots are host-constructed
    and fully optional. TaskInfo has a required identity core and optional
    remainder. AgentBuildContext gets its own dedicated test below because its
    scope is legitimately required.
    """
    if cls is TaskInfo:
        info = cls(task_id="t", run_id="r", thread_id="th", kind="lead")
        assert info.parent_task_id is None
        assert info.agent_name is None
        assert info.resumed is False
    else:
        assert cls() is not None


def test_system_model_observer_contract_reports_success_and_failure_shapes():
    class _Bare:
        pass

    app_store = ExtensionData("app")
    task_store = ExtensionData("task-1")
    request = SystemModelRequest(messages=("prompt",), model_name="system-model")
    success = SystemModelResult(response="answer", duration_ms=1.5)
    failure = SystemModelResult(error=RuntimeError("provider failed"), duration_ms=2.0)

    assert SystemOperationKind.GOAL.value == "goal"
    assert asyncio.run(SystemModelCallObserver.on_system_model_call(_Bare(), app_store, task_store, SystemOperationKind.GOAL, request, success)) is None
    assert asyncio.run(SystemModelCallObserver.on_system_model_call(_Bare(), app_store, task_store, SystemOperationKind.GOAL, request, failure)) is None


def test_system_model_request_normalizes_messages_into_an_immutable_sequence():
    """``messages`` is a snapshot of a message sequence, never a per-character view.

    Title and summarization pass a single prompt string, so a bare ``str`` must not
    reach observers as a ``Sequence`` whose items are characters. A live ``list`` from
    a call site must also be copied: the snapshot is documented as read-only, and the
    caller keeps mutating its own list after the observation is dispatched.
    """
    assert SystemModelRequest(messages="one prompt").messages == ("one prompt",)

    live: list[str] = ["first"]
    request = SystemModelRequest(messages=live)
    live.append("second")
    assert request.messages == ("first",)

    assert SystemModelRequest().messages == ()
    assert SystemModelRequest(messages=("already", "a", "tuple")).messages == ("already", "a", "tuple")


def test_run_evidence_pages_are_immutable_and_empty_by_default():
    assert issubclass(InvalidRunEvidenceCursor, ValueError)
    assert RunPage().items == ()
    assert RunPage().next_cursor is None
    assert RunPage().has_more is False
    assert RunEventPage().items == ()
    assert RunEventPage().next_after_seq is None


def test_bare_run_evidence_reader_fails_explicitly_instead_of_looking_caught_up():
    class _Bare:
        pass

    async def invoke():
        with pytest.raises(NotImplementedError):
            await RunEvidenceReader.list_changed_runs(_Bare(), cursor=None, limit=10)

    asyncio.run(invoke())


def test_task_store_from_runtime_reads_the_host_key():
    class _Runtime:
        def __init__(self, context):
            self.context = context

    store = ExtensionData("task-1")
    assert task_store_from_runtime(_Runtime({EXTENSION_TASK_STORE_KEY: store})) is store


def test_task_store_from_runtime_returns_none_on_missing_or_wrong_shape():
    class _Runtime:
        def __init__(self, context):
            self.context = context

    assert task_store_from_runtime(None) is None
    assert task_store_from_runtime(_Runtime({})) is None
    assert task_store_from_runtime(_Runtime("not-a-mapping")) is None
    assert task_store_from_runtime(_Runtime({EXTENSION_TASK_STORE_KEY: "wrong type"})) is None


def test_runtime_api_version_matches_the_installed_contract_package():
    """Every additive contract slice bumps both gates together."""
    from importlib.metadata import version

    assert API_VERSION == "0.2.16"
    assert API_VERSION == version("deerflow-extension-api")


def test_lookup_preserves_structural_registries_without_inferring_support_from_legacy_hooks():
    # Freeze the 0.2.14 surface independently of future changes to the protocol.
    methods = (
        "plugin",
        "knowledge_provider",
        "workspace_search",
        "run_event_store",
        "middlewares",
        "task_lifecycle",
        "system_model_observer",
        "agent_assembly_observer",
        "context_compaction_observer",
        "service",
        "routers",
    )
    legacy = type("Legacy", (), {name: lambda self, *args: None for name in methods})()
    assert isinstance(legacy, ExtensionRegistry)
    assert isinstance(legacy, RunEventStoreRegistry)
    assert not isinstance(legacy, CapabilityLookup)
    assert lookup_capability(legacy, RunEventStoreRegistry) is None
    with pytest.raises(CapabilityUnavailableError, match="RunEventStoreRegistry"):
        require_capability(legacy, RunEventStoreRegistry)


def test_lookup_ignores_an_unrelated_data_attribute():
    class Legacy:
        capability = "storage"

    assert lookup_capability(Legacy(), RunEventStoreRegistry) is None


def test_lookup_rejects_a_mismatched_handle_instead_of_reporting_absence():
    class BrokenHost:
        def capability(self, capability_type):
            return object()

    with pytest.raises(TypeError, match="object.*RunEventStoreRegistry"):
        require_capability(BrokenHost(), RunEventStoreRegistry)
