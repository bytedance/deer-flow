import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from deerflow.config.subagent_batches_config import SubagentBatchesConfig
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
from deerflow.subagents import batch_service as service_module
from deerflow.subagents.batch_runtime import BatchSubmitRequest
from deerflow.subagents.batch_service import SubagentBatchService
from deerflow.subagents.capacity import SubagentExecutionCapacity
from deerflow.utils import assembly_io

_MISSING = object()


@pytest.fixture
def isolated_assembly_pool(monkeypatch):
    # Lifecycle deadlines must not include work queued by other tests, while
    # retaining the real off-loop assembly and cancellation behavior.
    with ThreadPoolExecutor(max_workers=assembly_io._ASSEMBLY_WORKERS, thread_name_prefix="test-batch-assembly") as pool:
        monkeypatch.setattr(assembly_io, "_ASSEMBLY_EXECUTOR", pool)
        yield


class FakeStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"

    @property
    def is_terminal(self) -> bool:
        return self in {FakeStatus.COMPLETED, FakeStatus.FAILED, FakeStatus.CANCELLED, FakeStatus.TIMED_OUT}


@pytest.mark.parametrize(
    ("reason", "status_code", "error_code", "expected"),
    [
        ("transient", None, None, True),
        ("busy", None, None, True),
        ("circuit_open", None, None, True),
        ("transient", 503, None, True),
        ("quota", None, None, False),
        ("burst_rate", None, None, False),
        ("transient", 401, None, False),
        ("transient", 403, None, False),
        ("transient", 429, None, False),
        ("transient", None, "rate_limit_exceeded", False),
        ("transient", None, "rate_limit_error", False),
        ("transient", None, "limit_burst_rate", False),
        (None, None, None, False),
    ],
)
def test_provider_outage_detection_uses_the_llm_fallback_marker(reason, status_code, error_code, expected):
    metadata = {"deerflow_error_fallback": True}
    if reason is not None:
        metadata["error_reason"] = reason
    if status_code is not None:
        metadata["error_status_code"] = status_code
    if error_code is not None:
        metadata["error_code"] = error_code
    result = SimpleNamespace(ai_messages=[{"type": "ai", "additional_kwargs": metadata}])

    assert service_module._has_provider_unavailable_fallback(result) is expected


def test_provider_outage_detection_ignores_unmarked_error_text():
    result = SimpleNamespace(ai_messages=[{"type": "ai", "content": "provider unavailable"}])

    assert service_module._has_provider_unavailable_fallback(result) is False


def _request(**overrides) -> BatchSubmitRequest:
    values = {
        "user_id": "user-1",
        "thread_id": "thread-1",
        "run_id": "run-1",
        "tool_call_id": "call-1",
        "submission_key": "run-1:call-1",
        "title": "Records",
        "subagent_type": "general-purpose",
        "items": [{"key": "record-1", "prompt": "Process record 1"}],
        "max_live_items": None,
        "max_running_items": None,
        "execution_spec": {
            "subagent_config": {
                "name": "general-purpose",
                "description": "General purpose",
                "system_prompt": "Work carefully.",
            },
            "parent_model": "model-a",
            "knowledge_scope": {
                "version": 1,
                "mode": "selected",
                "dataset_ids": ["dataset-1"],
            },
        },
    }
    values.update(overrides)
    return BatchSubmitRequest(**values)


@pytest.mark.asyncio
async def test_read_browser_batch_item_projects_report_and_captured_evidence() -> None:
    repository = SimpleNamespace(
        get_batch=AsyncMock(return_value={"id": "batch-1", "thread_id": "thread-1"}),
        list_items=AsyncMock(
            return_value=[
                {
                    "id": "item-1",
                    "item_key": "record-1",
                    "position": 0,
                    "status": "succeeded",
                    "attempt": 1,
                    "model_name": "model-a",
                    "result": "A report",
                    "result_truncated": False,
                    "error": None,
                    "stop_reason": None,
                    "acceptance_criteria": ["file:answer.md exists"],
                    "acceptance_verdict": {"status": "passed"},
                    "result_artifact": {
                        "knowledge_sources": {
                            "version": 1,
                            "sources": [
                                {
                                    "id": "a" * 32 + "-1",
                                    "provider": "ragflow",
                                    "dataset_id": "dataset-1",
                                    "document_id": "document-1",
                                    "chunk_id": "chunk-1",
                                    "dataset_name": "Private KB",
                                    "document_name": "report.md",
                                    "text": "Captured excerpt",
                                    "pages": [2, True, 0, 3],
                                    "truncated": True,
                                    "secret": "must not escape",
                                },
                                {"provider": "other", "text": "drop me"},
                            ],
                            "omitted_count": 1,
                        }
                    },
                    "started_at": "2026-10-17T00:00:00Z",
                    "completed_at": "2026-10-17T00:01:00Z",
                    "updated_at": "2026-10-17T00:01:00Z",
                }
            ]
        ),
    )
    service = SubagentBatchService(
        repository=repository,
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )

    detail = await service.read_browser_batch_item(
        batch_id="batch-1",
        user_id="user-1",
        thread_id="thread-1",
        position=0,
    )

    assert detail["report"] == "A report"
    assert detail["acceptance_verdict"] == {"status": "passed"}
    assert detail["evidence"] == {
        "version": 1,
        "sources": [
            {
                "id": "a" * 32 + "-1",
                "provider": "ragflow",
                "dataset_id": "dataset-1",
                "document_id": "document-1",
                "chunk_id": "chunk-1",
                "dataset_name": "Private KB",
                "document_name": "report.md",
                "text": "Captured excerpt",
                "pages": [2, 3],
                "truncated": True,
            }
        ],
        "omitted_count": 1,
    }
    assert "secret" not in detail["evidence"]["sources"][0]
    repository.list_items.assert_awaited_once_with(
        "batch-1",
        user_id="user-1",
        offset=0,
        limit=1,
        include_result=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("field,limit", [("id", 256), ("dataset_id", 256), ("document_id", 256), ("chunk_id", 256), ("dataset_name", 512), ("document_name", 512), ("text", 16_000)])
@pytest.mark.parametrize("oversized", [False, True])
async def test_browser_evidence_bounds_legacy_rows(field, limit, oversized):
    source = {
        "id": "a" * 32 + "-1",
        "provider": "ragflow",
        "dataset_id": "dataset-1",
        "document_id": "document-1",
        "chunk_id": "chunk-1",
        "dataset_name": "Private KB",
        "document_name": "report.md",
        "text": "Captured excerpt",
        "pages": [2],
        "truncated": False,
    }
    source[field] = "x" * (limit + int(oversized))
    repository = SimpleNamespace(
        get_batch=AsyncMock(return_value={"id": "batch-1", "thread_id": "thread-1"}),
        list_items=AsyncMock(
            return_value=[
                {
                    "position": 0,
                    "result": "Stored report",
                    "prompt": "Private prompt",
                    "execution_spec": {"api_key": "private-key"},
                    "result_artifact": {"knowledge_sources": {"version": 1, "sources": [source], "omitted_count": 2}},
                }
            ]
        ),
    )
    service = SubagentBatchService(repository=repository, config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig())
    detail = await service.read_browser_batch_item(batch_id="batch-1", user_id="user-1", thread_id="thread-1", position=0)
    assert detail["report"] == "Stored report"
    assert detail["evidence"]["sources"] == ([] if oversized else [source])
    assert detail["evidence"]["omitted_count"] == 2 + int(oversized)
    assert "prompt" not in detail
    assert "execution_spec" not in detail


def test_browser_evidence_counts_valid_captured_excerpt_filtered_at_read():
    from langchain_core.messages import ToolMessage

    from deerflow.community.ragflow.formatting import format_retrieval_sources
    from deerflow.community.ragflow.sources import durable_source_artifact
    from deerflow.subagents.step_events import capture_step_message

    content, artifact = format_retrieval_sources(
        {"chunks": [{"id": "chunk", "dataset_id": "kb", "document_id": "doc", "content": "x" * 17_000}]},
        dataset_names_by_id={"kb": "Knowledge base"},
        max_chars_per_chunk=20_000,
        max_total_chars=30_000,
    )
    captured = []
    capture_step_message(ToolMessage(content=content, artifact=artifact, name="knowledge_search", tool_call_id="search", id="message"), captured, set())
    source_id = artifact["knowledge_sources"]["sources"][0]["id"]
    persisted = durable_source_artifact(captured, f"Claim [citation:1](#knowledge-{source_id})", max_chars=100_000)
    assert len(persisted["knowledge_sources"]["sources"][0]["text"]) == 17_000
    assert persisted["knowledge_sources"]["omitted_count"] == 0
    assert service_module._browser_evidence_snapshot(persisted) == {"version": 1, "sources": [], "omitted_count": 1}


@pytest.mark.parametrize("persisted_omissions", [0, 3])
def test_browser_evidence_source_cap_preserves_omissions(persisted_omissions):
    source = {"id": "a" * 32 + "-1", "provider": "ragflow", "dataset_id": "kb", "document_id": "doc", "chunk_id": "chunk", "dataset_name": "KB", "document_name": "Manual", "text": "Excerpt", "pages": [], "truncated": False}
    artifact = {"knowledge_sources": {"version": 1, "sources": [source] * 103, "omitted_count": persisted_omissions}}
    projected = service_module._browser_evidence_snapshot(artifact)
    assert len(projected["sources"]) == 100
    assert projected["omitted_count"] == persisted_omissions + 3
    assert artifact["knowledge_sources"]["omitted_count"] == persisted_omissions


@pytest.mark.asyncio
async def test_submit_keeps_batch_running_limit_separate_from_one_process_capacity() -> None:
    repository = SimpleNamespace(create_batch=AsyncMock(return_value={"id": "batch-1"}))
    service = SubagentBatchService(
        repository=repository,
        config=SubagentBatchesConfig(max_running_items_per_batch=32),
        runtime_config=SubagentRuntimeConfig(max_running=3),
    )

    result = await service.submit(_request(max_live_items=20, max_running_items=10))

    assert result == {"id": "batch-1"}
    assert repository.create_batch.await_args.kwargs["max_running_items"] == 10


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"max_running_items": 0}, "max_running_items must be between 1 and 64"),
        ({"max_live_items": 1, "max_running_items": 0}, "max_running_items must be between 1 and 64"),
        ({"max_live_items": 0}, "max_live_items must be between 1 and 1000"),
    ],
)
async def test_submit_reports_an_explicit_zero_limit_by_name(overrides: dict[str, int], expected: str) -> None:
    repository = SimpleNamespace(create_batch=AsyncMock(return_value={"id": "batch-1"}))
    service = SubagentBatchService(
        repository=repository,
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )

    with pytest.raises(ValueError, match=expected):
        await service.submit(_request(**overrides))

    repository.create_batch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "live", "running"),
    [
        ({}, 100, 3),
        ({"max_live_items": 40}, 40, 3),
        ({"max_live_items": 40, "max_running_items": 5}, 40, 5),
    ],
)
async def test_submit_defaults_only_the_limits_the_caller_omitted(overrides: dict[str, int], live: int, running: int) -> None:
    repository = SimpleNamespace(create_batch=AsyncMock(return_value={"id": "batch-1"}))
    service = SubagentBatchService(
        repository=repository,
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )

    await service.submit(_request(**overrides))

    kwargs = repository.create_batch.await_args.kwargs
    assert (kwargs["max_live_items"], kwargs["max_running_items"]) == (live, running)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thread_incarnation", "expected_present"),
    [
        ("incarnation-1", True),
        (None, True),
        (_MISSING, False),
    ],
)
@pytest.mark.parametrize(
    ("terminal_status", "fallback_metadata", "expected_provider_unavailable"),
    [
        (FakeStatus.COMPLETED, None, False),
        (FakeStatus.FAILED, {"error_reason": "transient"}, True),
        (FakeStatus.FAILED, {"error_reason": "transient", "error_status_code": 429}, False),
        (FakeStatus.FAILED, {"error_reason": "transient", "error_code": "rate_limit_error"}, False),
        (FakeStatus.FAILED, {"error_reason": "quota"}, False),
    ],
)
async def test_execute_item_marks_real_running_then_persists_terminal_result(
    monkeypatch,
    thread_incarnation,
    expected_present,
    terminal_status,
    fallback_metadata,
    expected_provider_unavailable,
) -> None:
    result = SimpleNamespace(
        status=FakeStatus.RUNNING,
        result=None,
        error=None,
        stop_reason=None,
        token_usage_records=None,
        ai_messages=[],
    )

    execution_spec = dict(_request().execution_spec)
    if thread_incarnation is not _MISSING:
        execution_spec[THREAD_INCARNATION_CONTEXT_KEY] = thread_incarnation

    class Repository:
        def __init__(self) -> None:
            self.marked_running = False
            self.finalized = None

        async def claim_items(self, **_kwargs):
            return [
                {
                    "id": "item-1",
                    "item_key": "record-1",
                    "prompt": "Process record 1",
                    "batch": {
                        "id": "batch-1",
                        "thread_id": "thread-1",
                        "user_id": "user-1",
                        "run_id": "run-1",
                        "execution_spec": execution_spec,
                    },
                }
            ]

        async def mark_item_running(self, *_args, **_kwargs):
            self.marked_running = True
            result.status = terminal_status
            result.result = "done" if terminal_status is FakeStatus.COMPLETED else None
            result.error = None if terminal_status is FakeStatus.COMPLETED else "provider failure"
            if fallback_metadata is not None:
                result.ai_messages = [
                    {
                        "type": "ai",
                        "additional_kwargs": {
                            "deerflow_error_fallback": True,
                            **fallback_metadata,
                        },
                    }
                ]
            return True

        async def renew_item_lease(self, *_args, **_kwargs):
            return {"valid": True, "cancel_requested": False}

        async def finalize_item(self, *_args, **kwargs):
            self.finalized = kwargs
            return True

    execution_capacity = SubagentExecutionCapacity(SubagentRuntimeConfig(max_running=1))
    executor_kwargs = {}

    class Executor:
        def __init__(self, **kwargs) -> None:
            executor_kwargs.update(kwargs)

        def execute_async(self, _prompt, task_id=None):
            assert task_id == "item-1"
            return "execution-1"

    repository = Repository()
    assembled_tool_kwargs = {}

    def assemble_tools(**kwargs):
        assembled_tool_kwargs.update(kwargs)
        return []

    monkeypatch.setattr(service_module, "get_app_config", lambda: SimpleNamespace())
    monkeypatch.setattr(service_module, "resolve_subagent_model_name", lambda *_args, **_kwargs: "model-a")
    monkeypatch.setattr(service_module, "SubagentExecutor", Executor)
    monkeypatch.setattr(service_module, "SubagentStatus", FakeStatus)
    monkeypatch.setattr(service_module, "get_background_task_result", lambda _execution_id: result)
    monkeypatch.setattr(service_module, "cleanup_background_task", lambda _execution_id: None)
    monkeypatch.setattr("deerflow.tools.get_available_tools", assemble_tools)
    service = SubagentBatchService(
        repository=repository,
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(max_running=1),
        execution_capacity=execution_capacity,
    )

    await service.run_once(now=service_module.datetime.now(service_module.UTC))
    await asyncio.gather(*list(service._executions.values()))

    assert repository.marked_running is True
    assert repository.finalized is not None
    assert repository.finalized["succeeded"] is (terminal_status is FakeStatus.COMPLETED)
    assert repository.finalized["result"] == ("done" if terminal_status is FakeStatus.COMPLETED else None)
    assert repository.finalized["provider_unavailable"] is expected_provider_unavailable
    assert executor_kwargs["execution_capacity"] is execution_capacity
    assert assembled_tool_kwargs["mcp_user_id"] == "user-1"
    assert executor_kwargs["knowledge_scope"] == {
        "version": 1,
        "mode": "selected",
        "dataset_ids": ["dataset-1"],
    }
    assert (THREAD_INCARNATION_CONTEXT_KEY in executor_kwargs) is expected_present
    if expected_present:
        assert executor_kwargs[THREAD_INCARNATION_CONTEXT_KEY] is thread_incarnation


@pytest.mark.asyncio
async def test_execute_item_polls_completion_without_waiting_for_lease_renewal(monkeypatch) -> None:
    result = SimpleNamespace(
        status=FakeStatus.PENDING,
        result=None,
        error=None,
        stop_reason=None,
        token_usage_records=None,
    )
    reads = 0

    class Repository:
        def __init__(self) -> None:
            self.finalized = None

        async def claim_items(self, **_kwargs):
            return [
                {
                    "id": "item-1",
                    "item_key": "record-1",
                    "prompt": "Process record 1",
                    "batch": {
                        "id": "batch-1",
                        "thread_id": "thread-1",
                        "user_id": "user-1",
                        "run_id": "run-1",
                        "execution_spec": _request().execution_spec,
                    },
                }
            ]

        async def mark_item_running(self, *_args, **_kwargs):
            raise AssertionError("a task that completes between polls need not expose running")

        async def renew_item_lease(self, *_args, **_kwargs):
            # Renew before assembly and revalidate before dispatch; neither
            # heartbeat nor polling should delay a task completing between polls.
            self.renews = getattr(self, "renews", 0) + 1
            return {"valid": True, "cancel_requested": False}

        async def finalize_item(self, *_args, **kwargs):
            self.finalized = kwargs
            return True

    class Executor:
        def __init__(self, **_kwargs) -> None:
            pass

        def execute_async(self, _prompt, task_id=None):
            assert task_id == "item-1"
            return "execution-1"

    def read_result(_execution_id):
        nonlocal reads
        reads += 1
        if reads > 1:
            result.status = FakeStatus.COMPLETED
            result.result = "fast result"
        return result

    repository = Repository()
    monkeypatch.setattr(service_module, "get_app_config", lambda: SimpleNamespace())
    monkeypatch.setattr(service_module, "resolve_subagent_model_name", lambda *_args, **_kwargs: "model-a")
    monkeypatch.setattr(service_module, "SubagentExecutor", Executor)
    monkeypatch.setattr(service_module, "SubagentStatus", FakeStatus)
    monkeypatch.setattr(service_module, "get_background_task_result", read_result)
    monkeypatch.setattr(service_module, "cleanup_background_task", lambda _execution_id: None)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kwargs: [])
    service = SubagentBatchService(
        repository=repository,
        config=SubagentBatchesConfig(poll_interval_seconds=0.1, lease_seconds=120),
        runtime_config=SubagentRuntimeConfig(max_running=1),
    )

    await service.run_once(now=service_module.datetime.now(service_module.UTC))
    await asyncio.wait_for(
        asyncio.gather(*list(service._executions.values())),
        timeout=1,
    )

    assert repository.finalized is not None
    assert repository.finalized["result"] == "fast result"
    assert repository.renews == 2


@pytest.mark.asyncio
async def test_failed_finalize_keeps_the_attempts_token_usage(monkeypatch) -> None:
    result = SimpleNamespace(
        status=FakeStatus.COMPLETED,
        result="done",
        error=None,
        stop_reason=None,
        token_usage_records=[{"input_tokens": 30, "output_tokens": 15, "total_tokens": 45}],
    )

    class Repository:
        def __init__(self) -> None:
            self.calls = []

        async def claim_items(self, **_kwargs):
            return [
                {
                    "id": "item-1",
                    "item_key": "record-1",
                    "prompt": "Process record 1",
                    "batch": {
                        "id": "batch-1",
                        "thread_id": "thread-1",
                        "user_id": "user-1",
                        "run_id": "run-1",
                        "execution_spec": _request().execution_spec,
                    },
                }
            ]

        async def mark_item_running(self, *_args, **_kwargs):
            return True

        async def renew_item_lease(self, *_args, **_kwargs):
            return {"valid": True, "cancel_requested": False}

        async def finalize_item(self, *_args, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise RuntimeError("commit rolled back")
            return True

    class Executor:
        def __init__(self, **_kwargs) -> None:
            pass

        def execute_async(self, _prompt, task_id=None):
            return "execution-1"

    repository = Repository()
    monkeypatch.setattr(service_module, "get_app_config", lambda: SimpleNamespace())
    monkeypatch.setattr(service_module, "resolve_subagent_model_name", lambda *_args, **_kwargs: "model-a")
    monkeypatch.setattr(service_module, "SubagentExecutor", Executor)
    monkeypatch.setattr(service_module, "SubagentStatus", FakeStatus)
    monkeypatch.setattr(service_module, "get_background_task_result", lambda _execution_id: result)
    monkeypatch.setattr(service_module, "cleanup_background_task", lambda _execution_id: None)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kwargs: [])
    service = SubagentBatchService(
        repository=repository,
        config=SubagentBatchesConfig(poll_interval_seconds=0.1, lease_seconds=120),
        runtime_config=SubagentRuntimeConfig(max_running=1),
    )

    await service.run_once(now=service_module.datetime.now(service_module.UTC))
    await asyncio.wait_for(asyncio.gather(*list(service._executions.values())), timeout=1)

    assert len(repository.calls) == 2
    retry = repository.calls[1]
    assert retry["succeeded"] is False
    assert retry["token_usage"] == {
        "input_tokens": 30,
        "output_tokens": 15,
        "total_tokens": 45,
        "by_model": {"model-a": {"input_tokens": 30, "output_tokens": 15, "total_tokens": 45}},
    }
    assert retry["model_name"] == "model-a"


class _Registry:
    """Executor registry double with the real cleanup and cancellation timing."""

    def __init__(self) -> None:
        self.results: dict[str, SimpleNamespace] = {}
        self.cancelled: list[str] = []
        self.forced: list[str] = []

    def get(self, execution_id):
        return self.results.get(execution_id)

    def cleanup(self, execution_id) -> None:
        # The real cleanup_background_task keeps entries that are not terminal.
        result = self.results.get(execution_id)
        if result is not None and result.status.is_terminal:
            del self.results[execution_id]

    def force(self, execution_id) -> None:
        self.forced.append(execution_id)
        self.results.pop(execution_id, None)

    def cancel(self, execution_id) -> None:
        self.cancelled.append(execution_id)
        result = self.results.get(execution_id)
        if result is not None:
            # The executor turns a cancelled run terminal on its own loop,
            # after the caller has already left its finally block.
            asyncio.get_running_loop().call_later(0.05, setattr, result, "status", FakeStatus.CANCELLED)


def _install_registry(monkeypatch, registry: _Registry) -> None:
    monkeypatch.setattr(service_module, "SubagentStatus", FakeStatus)
    monkeypatch.setattr(service_module, "get_background_task_result", registry.get)
    monkeypatch.setattr(service_module, "cleanup_background_task", registry.cleanup)
    monkeypatch.setattr(service_module, "force_cleanup_background_task", registry.force)
    monkeypatch.setattr(service_module, "request_cancel_background_task", registry.cancel)
    monkeypatch.setattr(service_module, "run_on_isolated_subagent_loop", asyncio.ensure_future)


def _running_item_service(monkeypatch, registry: _Registry, *, mark_item_running) -> tuple[SubagentBatchService, SimpleNamespace]:
    registry.results["execution-1"] = SimpleNamespace(status=FakeStatus.RUNNING, result=None, error=None, stop_reason=None, token_usage_records=None)
    finalized = SimpleNamespace(kwargs=None)

    class Repository:
        async def claim_items(self, **_kwargs):
            return [
                {
                    "id": "item-1",
                    "item_key": "record-1",
                    "prompt": "Process record 1",
                    "batch": {"id": "batch-1", "thread_id": "thread-1", "user_id": "user-1", "run_id": "run-1", "execution_spec": _request().execution_spec},
                }
            ]

        async def renew_item_lease(self, *_args, **_kwargs):
            return {"valid": True, "cancel_requested": False}

        async def mark_item_running(self, *_args, **_kwargs):
            return await mark_item_running()

        async def finalize_item(self, *_args, **kwargs):
            finalized.kwargs = kwargs
            return True

    class Executor:
        def __init__(self, **_kwargs) -> None:
            pass

        def execute_async(self, _prompt, task_id=None):
            return "execution-1"

    _install_registry(monkeypatch, registry)
    monkeypatch.setattr(service_module, "get_app_config", lambda: SimpleNamespace())
    monkeypatch.setattr(service_module, "resolve_subagent_model_name", lambda *_args, **_kwargs: "model-a")
    monkeypatch.setattr(service_module, "SubagentExecutor", Executor)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kwargs: [])
    service = SubagentBatchService(
        repository=Repository(),
        config=SubagentBatchesConfig(poll_interval_seconds=0.1, lease_seconds=120),
        runtime_config=SubagentRuntimeConfig(max_running=1),
    )
    return service, finalized


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=timeout)


@pytest.mark.asyncio
async def test_terminal_item_waits_for_execution_cleanup_before_finalizing(monkeypatch) -> None:
    registry = _Registry()
    terminal_published = asyncio.Event()

    async def mark_item_running():
        result = registry.results["execution-1"]
        result.status = FakeStatus.COMPLETED
        result.result = "done"
        terminal_published.set()
        return True

    service, finalized = _running_item_service(
        monkeypatch,
        registry,
        mark_item_running=mark_item_running,
    )
    execution_done = asyncio.Event()
    registry.results["execution-1"].execution_done_event = execution_done

    await service.run_once(now=service_module.datetime.now(service_module.UTC))
    await asyncio.wait_for(terminal_published.wait(), timeout=1)
    await asyncio.sleep(0.15)
    assert finalized.kwargs is None

    execution_done.set()
    await asyncio.wait_for(
        asyncio.gather(*list(service._executions.values())),
        timeout=1,
    )

    assert finalized.kwargs is not None
    assert finalized.kwargs["succeeded"] is True
    assert finalized.kwargs["result"] == "done"


@pytest.mark.asyncio
async def test_stopped_item_releases_its_execution_once_it_turns_terminal(monkeypatch) -> None:
    # stop() cancels the item task while its subagent is still running, so the
    # finally-block cleanup alone saw a live entry, kept it, and nothing ever
    # removed the SubagentResult (with its whole transcript) afterwards.
    registry = _Registry()
    running = asyncio.Event()

    async def mark_item_running():
        running.set()
        return True

    service, finalized = _running_item_service(monkeypatch, registry, mark_item_running=mark_item_running)
    await service.run_once(now=service_module.datetime.now(service_module.UTC))
    await asyncio.wait_for(running.wait(), timeout=1)

    await asyncio.wait_for(service.stop(), timeout=1)

    assert "execution-1" in registry.cancelled
    await _wait_until(lambda: "execution-1" not in registry.results)
    assert registry.forced == []
    assert finalized.kwargs is None


@pytest.mark.asyncio
async def test_item_error_cancels_and_releases_an_unfinished_execution(monkeypatch, isolated_assembly_pool) -> None:
    # A repository error while polling fails the durable item; the subagent
    # must not keep running unsupervised, nor stay in the registry.
    registry = _Registry()

    async def mark_item_running():
        raise RuntimeError("database is locked")

    service, finalized = _running_item_service(monkeypatch, registry, mark_item_running=mark_item_running)
    await service.run_once(now=service_module.datetime.now(service_module.UTC))
    await asyncio.wait_for(asyncio.gather(*list(service._executions.values())), timeout=1)

    assert finalized.kwargs is not None and finalized.kwargs["succeeded"] is False
    assert registry.cancelled == ["execution-1"]
    await _wait_until(lambda: "execution-1" not in registry.results)
    assert registry.forced == []


@pytest.mark.asyncio
async def test_release_removes_an_execution_that_never_turns_terminal(monkeypatch) -> None:
    # Cancellation is cooperative; a run that ignores it must not keep its
    # entry, or this poll, alive forever.
    registry = _Registry()
    registry.results["execution-1"] = SimpleNamespace(status=FakeStatus.RUNNING)
    _install_registry(monkeypatch, registry)

    await asyncio.wait_for(service_module._release_when_terminal("execution-1", poll_seconds=0.01, max_wait_seconds=0.05), timeout=1)

    assert registry.forced == ["execution-1"]
    assert registry.results == {}


@pytest.mark.asyncio
async def test_release_survives_an_unavailable_subagent_loop(monkeypatch) -> None:
    # Runs in a finally block: failing to schedule must not replace the
    # in-flight CancelledError, and must not strand an unawaited coroutine.
    registry = _Registry()
    registry.results["execution-1"] = SimpleNamespace(status=FakeStatus.RUNNING)
    _install_registry(monkeypatch, registry)
    submitted = []

    def unavailable(coro):
        submitted.append(coro)
        raise RuntimeError("Isolated subagent event loop shutdown is still pending")

    monkeypatch.setattr(service_module, "run_on_isolated_subagent_loop", unavailable)
    service = SubagentBatchService(repository=SimpleNamespace(), config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig())

    service._release_execution("execution-1")

    assert registry.cancelled == ["execution-1"]
    assert len(submitted) == 1 and submitted[0].cr_frame is None


@pytest.mark.asyncio
async def test_executor_admission_failure_requeues_instead_of_finalizing(monkeypatch) -> None:
    result = SimpleNamespace(
        status=FakeStatus.FAILED,
        result=None,
        error="Process-wide subagent capacity is full",
        stop_reason=None,
        token_usage_records=None,
        admission_failure=True,
    )

    class Repository:
        def __init__(self) -> None:
            self.requeued = None
            self.finalized = False

        async def claim_items(self, **_kwargs):
            return [
                {
                    "id": "item-1",
                    "item_key": "record-1",
                    "prompt": "Process record 1",
                    "batch": {
                        "id": "batch-1",
                        "thread_id": "thread-1",
                        "user_id": "user-1",
                        "run_id": "run-1",
                        "execution_spec": _request().execution_spec,
                    },
                }
            ]

        async def renew_item_lease(self, *_args, **_kwargs):
            return {"valid": True, "cancel_requested": False}

        async def requeue_item_after_admission_failure(self, item_id, **kwargs):
            self.requeued = (item_id, kwargs)
            return True

        async def finalize_item(self, *_args, **_kwargs):
            self.finalized = True
            return True

    class Executor:
        def __init__(self, **_kwargs) -> None:
            pass

        def execute_async(self, _prompt, task_id=None):
            assert task_id == "item-1"
            return "execution-1"

    repository = Repository()
    monkeypatch.setattr(service_module, "get_app_config", lambda: SimpleNamespace())
    monkeypatch.setattr(service_module, "resolve_subagent_model_name", lambda *_args, **_kwargs: "model-a")
    monkeypatch.setattr(service_module, "SubagentExecutor", Executor)
    monkeypatch.setattr(service_module, "SubagentStatus", FakeStatus)
    monkeypatch.setattr(service_module, "get_background_task_result", lambda _execution_id: result)
    monkeypatch.setattr(service_module, "cleanup_background_task", lambda _execution_id: None)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kwargs: [])
    service = SubagentBatchService(
        repository=repository,
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(max_running=1),
    )

    await service.run_once(now=service_module.datetime.now(service_module.UTC))
    await asyncio.gather(*list(service._executions.values()))

    assert repository.requeued is not None
    assert repository.requeued[0] == "item-1"
    assert repository.finalized is False


@pytest.mark.asyncio
async def test_cancel_during_tool_assembly_skips_launch(monkeypatch, tmp_path) -> None:
    """A batch cancelled while tool assembly is blocked must not launch.

    Regression (review of 249dba82): ``_execute_item()`` called
    ``executor.execute_async()`` unconditionally after assembly, so
    ``cancel_batch()`` landing while assembly was blocked in the worker thread
    terminalized the durable item but could not stop the not-yet-started
    execution, and the orphaned launch still invoked the model.
    """
    import threading
    from datetime import UTC, datetime

    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.subagent_batches import SubagentBatchRepository

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        repository = SubagentBatchRepository(get_session_factory())
        await repository.create_batch(
            batch_id="batch-1",
            user_id="user-1",
            thread_id="thread-1",
            run_id="run-1",
            tool_call_id="call-1",
            submission_key="run-1:call-1",
            title="Cancelled during assembly",
            subagent_type="general-purpose",
            items=[{"key": "record-1", "prompt": "Process record 1"}],
            max_live_items=2,
            max_running_items=1,
            max_attempts=2,
            execution_spec={
                "subagent_config": {
                    "name": "general-purpose",
                    "description": "test",
                    "system_prompt": "sys",
                },
            },
        )
        service = SubagentBatchService(
            repository=repository,
            config=SubagentBatchesConfig(lease_seconds=60),
            runtime_config=SubagentRuntimeConfig(max_running=3),
            app_config=SimpleNamespace(),
        )
        claimed = await repository.claim_items(
            now=datetime.now(UTC),
            lease_owner="assembly-claim",
            lease_seconds=60,
            limit=10,
        )
        assert len(claimed) == 1
        item = claimed[0]
        assert item["batch"]["id"] == "batch-1"

        assembly_started = threading.Event()
        assembly_release = threading.Event()

        def _blocking_assembly(**_kwargs):
            # Real blocking wait in the assembly-pool worker: parks assembly
            # until the test has cancelled the batch.
            assembly_started.set()
            assembly_release.wait(timeout=15)
            return []

        monkeypatch.setattr("deerflow.tools.get_available_tools", _blocking_assembly)
        monkeypatch.setattr(service_module, "SubagentStatus", FakeStatus)
        monkeypatch.setattr(service_module, "resolve_subagent_model_name", lambda *_a, **_k: "test-model")
        monkeypatch.setattr(service_module, "request_cancel_background_task", lambda _execution_id: None)

        launched: list[str] = []

        class _Executor:
            def __init__(self, **_kwargs) -> None:
                pass

            def execute_async(self, _prompt, task_id=None):
                launched.append(task_id or "generated")
                return task_id or "generated"

        monkeypatch.setattr(service_module, "SubagentExecutor", _Executor)
        monkeypatch.setattr(
            service_module,
            "get_background_task_result",
            lambda _execution_id: SimpleNamespace(
                status=FakeStatus.COMPLETED,
                result="done",
                error=None,
                stop_reason=None,
                token_usage_records=[],
            ),
        )

        item_task = asyncio.create_task(service._execute_item(item, lease_owner="assembly-claim"))
        assert await asyncio.to_thread(assembly_started.wait, 15)

        cancelled = await service.cancel_batch(batch_id="batch-1", user_id="user-1")
        assert cancelled is not None

        assembly_release.set()
        await asyncio.wait_for(item_task, timeout=10)

        assert launched == [], "cancelled work must not launch after assembly"
        batch = await repository.get_batch("batch-1", user_id="user-1")
        assert batch is not None
        assert batch["counts"]["cancelled"] == 1
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_start_cannot_replace_poller_while_stop_is_draining(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )
    poller_entered = asyncio.Event()
    allow_poller_exit = asyncio.Event()

    async def blocking_poller() -> None:
        poller_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await allow_poller_exit.wait()

    monkeypatch.setattr(service, "_run", blocking_poller)
    await service.start()
    original_poller = service._poller
    assert original_poller is not None
    await asyncio.wait_for(poller_entered.wait(), timeout=1)

    stop_task = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    assert not stop_task.done()
    assert service._poller is original_poller
    with pytest.raises(RuntimeError, match="before stop completes"):
        await service.start()
    assert service._poller is original_poller

    allow_poller_exit.set()
    await asyncio.wait_for(stop_task, timeout=1)
    assert original_poller.done()
    assert service._poller is None
    assert not service._stopping

    await service.start()
    restarted_poller = service._poller
    assert restarted_poller is not None
    assert restarted_poller is not original_poller
    await asyncio.wait_for(service.stop(), timeout=1)
    assert restarted_poller.done()
    assert service._poller is None


@pytest.mark.asyncio
async def test_restarted_batch_stop_cancels_and_drains_owned_work(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )
    poller_entered = asyncio.Event()
    item_entered = asyncio.Event()
    requested: list[str] = []
    owned_tasks: list[asyncio.Task[None]] = []

    async def poller() -> None:
        poller_entered.set()
        await asyncio.Future()

    async def item_work() -> None:
        item_entered.set()
        await asyncio.Future()

    monkeypatch.setattr(service, "_run", poller)
    monkeypatch.setattr(service_module, "request_cancel_background_task", requested.append)

    try:
        await service.start()
        first_poller = service._poller
        assert first_poller is not None
        owned_tasks.append(first_poller)
        await asyncio.wait_for(poller_entered.wait(), timeout=1)
        await asyncio.wait_for(service.stop(), timeout=1)
        first_cleanup = service._stop_cleanup_task
        assert first_poller.done()

        poller_entered.clear()
        await service.start()
        restarted_poller = service._poller
        assert restarted_poller is not None
        assert restarted_poller is not first_poller
        owned_tasks.append(restarted_poller)
        await asyncio.wait_for(poller_entered.wait(), timeout=1)

        item_task = asyncio.create_task(item_work())
        owned_tasks.append(item_task)
        service._executions["item-2"] = item_task
        service._execution_ids["item-2"] = "execution-2"
        service._item_batches["item-2"] = "batch-2"
        await asyncio.wait_for(item_entered.wait(), timeout=1)

        await asyncio.wait_for(service.stop(), timeout=1)
        assert requested == ["execution-2"]
        assert restarted_poller.done()
        assert item_task.done()
        assert service._poller is None
        assert service._executions == {}
        assert service._execution_ids == {}
        assert service._item_batches == {}
        assert service._stop.is_set()
        assert not service._stopping
        second_cleanup = service._stop_cleanup_task
        assert second_cleanup is not None
        assert second_cleanup is not first_cleanup
        assert second_cleanup.done()

        await asyncio.wait_for(service.stop(), timeout=1)
        assert service._stop_cleanup_task is second_cleanup
        assert requested == ["execution-2"]
    finally:
        for task in owned_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*owned_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_concurrent_batch_stops_share_one_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )
    poller_entered = asyncio.Event()
    poller_cancelled = asyncio.Event()
    release_poller = asyncio.Event()
    drain_calls = 0

    async def reluctant_poller() -> None:
        poller_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            poller_cancelled.set()
            await release_poller.wait()

    original_drain = service._drain_stop

    async def counted_drain(poller, tasks) -> None:
        nonlocal drain_calls
        drain_calls += 1
        await original_drain(poller, tasks)

    monkeypatch.setattr(service, "_run", reluctant_poller)
    monkeypatch.setattr(service, "_drain_stop", counted_drain)
    await service.start()
    await asyncio.wait_for(poller_entered.wait(), timeout=1)

    first_stop = asyncio.create_task(service.stop())
    await asyncio.wait_for(poller_cancelled.wait(), timeout=1)
    cleanup_task = service._stop_cleanup_task
    second_stop = asyncio.create_task(service.stop())
    await asyncio.sleep(0)

    assert cleanup_task is not None
    assert service._stop_cleanup_task is cleanup_task
    assert service._stop_drains == 1
    assert drain_calls == 1
    assert not first_stop.done()
    assert not second_stop.done()

    release_poller.set()
    await asyncio.wait_for(asyncio.gather(first_stop, second_stop), timeout=1)
    assert service._stop_cleanup_task is cleanup_task
    assert cleanup_task.done()
    assert service._stop_drains == 0
    assert not service._stopping
    assert drain_calls == 1


@pytest.mark.asyncio
async def test_cancelled_batch_stop_allows_successful_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )
    poller_entered = asyncio.Event()
    release_poller = asyncio.Event()

    async def reluctant_poller() -> None:
        poller_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await release_poller.wait()

    monkeypatch.setattr(service, "_run", reluctant_poller)
    await service.start()
    original_poller = service._poller
    await asyncio.wait_for(poller_entered.wait(), timeout=1)

    first_stop = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    cleanup_task = service._stop_cleanup_task
    first_stop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_stop

    assert cleanup_task is not None
    assert service._stop_cleanup_task is cleanup_task
    assert service._stop_drains == 1
    assert service._stopping
    assert original_poller is not None
    assert not original_poller.done()
    assert not original_poller.cancelled()
    with pytest.raises(RuntimeError, match="before stop completes"):
        await service.start()

    retry_stop = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    assert service._stop_cleanup_task is cleanup_task
    assert not retry_stop.done()

    release_poller.set()
    await asyncio.wait_for(retry_stop, timeout=1)
    assert original_poller.done()
    assert service._poller is None
    assert service._stop_cleanup_task is cleanup_task
    assert cleanup_task.done()
    assert service._stop_drains == 0
    assert not service._stopping

    await service.start()
    restarted_poller = service._poller
    assert restarted_poller is not None
    assert restarted_poller is not original_poller
    await asyncio.wait_for(service.stop(), timeout=1)
    assert restarted_poller.done()
    assert service._poller is None


@pytest.mark.asyncio
async def test_batch_stop_cleanup_failure_is_reported_to_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )
    poller_entered = asyncio.Event()
    release_poller = asyncio.Event()
    cleanup_error = RuntimeError("stop cleanup failed")

    async def reluctant_poller() -> None:
        poller_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await release_poller.wait()

    class FailingClearDict(dict):
        def clear(self) -> None:
            raise cleanup_error

    monkeypatch.setattr(service, "_run", reluctant_poller)
    service._executions = FailingClearDict()
    await service.start()
    await asyncio.wait_for(poller_entered.wait(), timeout=1)
    first_stop = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    first_stop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_stop

    cleanup_task = service._stop_cleanup_task
    assert cleanup_task is not None
    release_poller.set()
    with pytest.raises(RuntimeError, match="stop cleanup failed"):
        await asyncio.wait_for(asyncio.shield(cleanup_task), timeout=1)

    assert service._stopping
    with pytest.raises(RuntimeError, match="before stop completes"):
        await service.start()

    with pytest.raises(RuntimeError, match="stop cleanup failed") as raised:
        await service.stop()
    assert raised.value is cleanup_error
    assert service._stop_cleanup_task is cleanup_task


@pytest.mark.asyncio
async def test_release_logs_a_failure_on_the_subagent_loop(monkeypatch, caplog) -> None:
    # The release runs as a concurrent future, which never reports an
    # exception nobody retrieved; a failing release would leak its entry
    # without a trace.
    registry = _Registry()
    registry.results["execution-1"] = SimpleNamespace(status=FakeStatus.RUNNING)
    _install_registry(monkeypatch, registry)
    loop = asyncio.get_running_loop()
    scheduled = []

    def subagent_loop(coro):
        scheduled.append(asyncio.run_coroutine_threadsafe(coro, loop))
        return scheduled[-1]

    def registry_unavailable(_execution_id):
        raise RuntimeError("registry lock poisoned")

    monkeypatch.setattr(service_module, "run_on_isolated_subagent_loop", subagent_loop)
    service = SubagentBatchService(repository=SimpleNamespace(), config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig())

    service._release_execution("execution-1")
    monkeypatch.setattr(service_module, "get_background_task_result", registry_unavailable)
    with caplog.at_level(logging.ERROR, logger=service_module.__name__):
        await _wait_until(lambda: scheduled[0].done() and not service_module._pending_releases)

    failures = [record for record in caplog.records if "execution-1" in record.getMessage()]
    assert len(failures) == 1 and failures[0].levelno == logging.ERROR
    assert str(failures[0].exc_info[1]) == "registry lock poisoned"


@pytest.mark.asyncio
async def test_terminal_item_cleanup_fence_budget_does_not_renew_forever(monkeypatch, caplog) -> None:
    registry = _Registry()
    execution_done = asyncio.Event()
    cleanup_requests = []

    async def mark_item_running():
        result = registry.results["execution-1"]
        result.status = FakeStatus.TIMED_OUT
        result.error = "Execution timed out"
        return True

    service, finalized = _running_item_service(monkeypatch, registry, mark_item_running=mark_item_running)
    registry.results["execution-1"].execution_done_event = execution_done
    monkeypatch.setattr(service_module, "_TERMINAL_CLEANUP_GRACE_SECONDS", 0.0, raising=False)
    # Like the real registry, retain the result while resource teardown is live.
    monkeypatch.setattr(service_module, "cleanup_background_task", cleanup_requests.append)
    await service.run_once(now=service_module.datetime.now(service_module.UTC))
    workers = list(service._executions.values())
    try:
        with caplog.at_level(logging.WARNING, logger=service_module.__name__):
            await asyncio.wait_for(asyncio.gather(*workers), timeout=0.5)
        assert finalized.kwargs is not None
        assert finalized.kwargs["succeeded"] is False
        assert finalized.kwargs["error"] == "Execution timed out"
        assert not execution_done.is_set()
        assert registry.get("execution-1") is not None
        assert cleanup_requests == ["execution-1"]
        assert registry.forced == []
        assert "cleanup" in caplog.text.lower()
        assert not service._execution_ids
    finally:
        execution_done.set()
        await asyncio.gather(*workers, return_exceptions=True)
        registry.cleanup("execution-1")


def test_usage_keeps_each_models_tokens_and_cache_hits() -> None:
    usage = service_module._usage(
        [
            {"model_name": "provider-a", "input_tokens": 100, "output_tokens": 10, "total_tokens": 110, "cache_read_tokens": 70},
            {"model_name": None, "input_tokens": 5, "output_tokens": 1, "total_tokens": 6},
            {"model_name": "provider-a", "input_tokens": 20, "output_tokens": 2, "total_tokens": 22},
        ],
        "model-a",
    )
    assert usage == {
        "input_tokens": 125,
        "output_tokens": 13,
        "total_tokens": 138,
        "cache_read_tokens": 70,
        "by_model": {
            "provider-a": {"input_tokens": 120, "output_tokens": 12, "total_tokens": 132, "cache_read_tokens": 70},
            "model-a": {"input_tokens": 5, "output_tokens": 1, "total_tokens": 6},
        },
    }
    assert service_module._usage([], "model-a") is None


_RECORDED_VIEW = {"skills": ["my-skill"], "revision": {"policy": ["my-skill"], "source_signature": "src", "view_signature": "view"}}


class _FakeViewPin:
    def __init__(self, *, refresh_ok: bool = True, on_release=None, refreshed_after: int | None = None) -> None:
        self.skills = ("my-skill",)
        self.holder = "batch batch-1"
        self.refresh_ok = refresh_ok
        # Expiry is separate from refresh: a revoked skill fails the refresh
        # of a pin that has not expired.
        self.live = True
        self.on_release = on_release
        self.refreshes = 0
        self.released = 0
        # Set (from the file pool's thread) once this many refreshes ran.
        self.refreshed = threading.Event()
        self.refreshed_after = refreshed_after

    def refresh(self) -> bool:
        self.refreshes += 1
        if self.refreshed_after is not None and self.refreshes >= self.refreshed_after:
            self.refreshed.set()
        return self.refresh_ok

    def is_live(self) -> bool:
        return self.live

    def release(self) -> None:
        self.released += 1
        if self.on_release is not None:
            self.on_release()


def _view_pin_service(monkeypatch, *, pin, finish_on_running=True, shares_view=None, on_pin=None, running_after: threading.Event | None = None):
    """One leased item whose spec records the lead's view; returns (service, state)."""
    result = SimpleNamespace(status=FakeStatus.RUNNING, result=None, error=None, stop_reason=None, token_usage_records=None)
    state = SimpleNamespace(result=result, pins=[], launched=[], executor_kwargs={}, cancelled=[], cancel_requested=False)
    subagent_config = {**_request().execution_spec["subagent_config"], "skills": ["my-skill"]}
    execution_spec = {**_request().execution_spec, "subagent_config": subagent_config, "parent_sandbox_skill_view": _RECORDED_VIEW}

    class Repository:
        finalized = None

        async def claim_items(self, **_kwargs):
            return [
                {
                    "id": "item-1",
                    "item_key": "record-1",
                    "prompt": "Process record 1",
                    "batch": {"id": "batch-1", "thread_id": "thread-1", "user_id": "user-1", "run_id": "run-1", "execution_spec": execution_spec},
                }
            ]

        async def mark_item_running(self, *_args, **_kwargs):
            if running_after is not None:
                # A slow status update stalls the poll loop until then.
                assert await asyncio.to_thread(running_after.wait, 10)
            if finish_on_running:
                result.status = FakeStatus.COMPLETED
                result.result = "done"
            return True

        async def renew_item_lease(self, *_args, **_kwargs):
            # cancel_batch terminalizes the item: its lease is gone.
            return {"valid": not state.cancel_requested, "cancel_requested": state.cancel_requested}

        async def finalize_item(self, *_args, **kwargs):
            self.finalized = kwargs
            return True

    def pin_view(recorded, **kwargs):
        state.pins.append((recorded, kwargs))
        if on_pin is not None:
            on_pin(state)
        return pin

    class Executor:
        def __init__(self, **kwargs) -> None:
            state.executor_kwargs.update(kwargs)
            self.shares_parent_sandbox_view = shares_view

        def execute_async(self, _prompt, task_id=None):
            state.launched.append(task_id)
            return "execution-1"

    def cancel(execution_id):
        state.cancelled.append(execution_id)
        result.status = FakeStatus.CANCELLED

    app_config = SimpleNamespace()
    state.app_config = app_config
    repository = Repository()
    state.repository = repository
    monkeypatch.setattr(service_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(service_module, "resolve_subagent_model_name", lambda *_args, **_kwargs: "model-a")
    monkeypatch.setattr(service_module, "pin_parent_sandbox_skill_view", pin_view)
    monkeypatch.setattr(service_module, "_pin_refresh_seconds", lambda _lease_seconds: 0.0)
    monkeypatch.setattr(service_module, "SubagentExecutor", Executor)
    monkeypatch.setattr(service_module, "SubagentStatus", FakeStatus)
    monkeypatch.setattr(service_module, "get_background_task_result", lambda _execution_id: result)
    monkeypatch.setattr(service_module, "cleanup_background_task", lambda _execution_id: None)
    monkeypatch.setattr(service_module, "request_cancel_background_task", cancel)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **_kwargs: [])
    service = SubagentBatchService(
        repository=repository,
        config=SubagentBatchesConfig(poll_interval_seconds=0.1),
        runtime_config=SubagentRuntimeConfig(max_running=1),
        execution_capacity=SubagentExecutionCapacity(SubagentRuntimeConfig(max_running=1)),
    )
    return service, state


async def _run_items(service) -> None:
    await service.run_once(now=service_module.datetime.now(service_module.UTC))
    await asyncio.gather(*list(service._executions.values()))


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False])
async def test_execute_item_passes_the_pinned_lead_skill_view(monkeypatch, pinned) -> None:
    pin = _FakeViewPin() if pinned else None
    service, state = _view_pin_service(monkeypatch, pin=pin, shares_view=True if pinned else None)
    finalized_at_release = []
    if pin is not None:
        # The run has stopped: the pin goes before acceptance and finalizing.
        pin.on_release = lambda: finalized_at_release.append(state.repository.finalized)

    await _run_items(service)

    assert state.repository.finalized["succeeded"] is True
    recorded, kwargs = state.pins[0]
    assert recorded == _RECORDED_VIEW
    assert kwargs["item_skills"] == ["my-skill"]
    assert (kwargs["thread_id"], kwargs["user_id"], kwargs["app_config"]) == ("thread-1", "user-1", state.app_config)
    assert kwargs["owner"].startswith("item-1:")
    assert kwargs["holder"] == "batch batch-1"
    assert kwargs["ttl_seconds"] == 2 * SubagentBatchesConfig().lease_seconds
    if pinned:
        assert state.executor_kwargs["parent_sandbox_skills"] == ("my-skill",)
        assert pin.released == 1
        assert finalized_at_release == [None]
    else:
        assert "parent_sandbox_skills" not in state.executor_kwargs


@pytest.mark.asyncio
async def test_cancel_while_pinning_the_view_skips_the_launch(monkeypatch) -> None:
    # The batch is cancelled while the worker verifies and pins the lead's
    # view; the lease check after that last awaited step must see it.
    pin = _FakeViewPin()

    def cancel_batch(state):
        state.cancel_requested = True

    service, state = _view_pin_service(monkeypatch, pin=pin, on_pin=cancel_batch)

    await _run_items(service)

    assert state.pins
    assert state.launched == []
    assert state.executor_kwargs == {}
    assert pin.released == 1


@pytest.mark.asyncio
async def test_lost_view_pin_cancels_the_running_item(monkeypatch) -> None:
    pin = _FakeViewPin(refresh_ok=False)
    service, state = _view_pin_service(monkeypatch, pin=pin, finish_on_running=False, shares_view=True)

    await _run_items(service)

    assert state.launched == ["item-1"]
    assert pin.refreshes == 1  # no further refresh once it failed
    assert state.cancelled == ["execution-1"]
    assert state.repository.finalized["succeeded"] is False
    assert pin.released == 1


@pytest.mark.asyncio
async def test_a_pin_that_lapses_during_the_last_renewal_launches_isolated(monkeypatch) -> None:
    # The renewal confirms the item's lease, not the pin: another run may
    # rebuild the view once the pin has expired.
    pin = _FakeViewPin()
    service, state = _view_pin_service(monkeypatch, pin=pin)
    renew = state.repository.renew_item_lease

    async def renew_while_the_pin_expires(*args, **kwargs):
        pin.live = False
        return await renew(*args, **kwargs)

    state.repository.renew_item_lease = renew_while_the_pin_expires

    await _run_items(service)

    assert state.launched == ["item-1"]
    assert "parent_sandbox_skills" not in state.executor_kwargs
    assert pin.refreshes == 0  # no heartbeat for a pin the item does not use
    await _wait_until(lambda: pin.released == 1)
    assert state.repository.finalized["succeeded"] is True


@pytest.mark.asyncio
async def test_view_pin_is_refreshed_while_the_poll_loop_stalls(monkeypatch) -> None:
    # The pin's lifetime must not depend on the item's status polling.
    pin = _FakeViewPin(refreshed_after=3)
    service, state = _view_pin_service(monkeypatch, pin=pin, shares_view=True, running_after=pin.refreshed)

    await asyncio.wait_for(_run_items(service), timeout=15)

    assert pin.refreshes >= 3
    assert state.repository.finalized["succeeded"] is True
    assert pin.released == 1


@pytest.mark.asyncio
async def test_item_with_its_own_view_releases_the_pin_early(monkeypatch) -> None:
    statuses_at_release = []

    def finish(state):
        statuses_at_release.append(state.result.status)
        state.result.status = FakeStatus.COMPLETED
        state.result.result = "done"

    pin = _FakeViewPin()
    service, state = _view_pin_service(monkeypatch, pin=pin, finish_on_running=False, shares_view=False)
    pin.on_release = lambda: finish(state)

    await _run_items(service)

    assert statuses_at_release == [FakeStatus.RUNNING]
    assert pin.refreshes == 0
    assert pin.released == 1
    assert state.repository.finalized["succeeded"] is True


@pytest.mark.parametrize(
    ("item_skills", "authorization", "recorded", "expected_call"),
    [
        (["my-skill"], False, _RECORDED_VIEW, True),
        (["my-skill", "extra"], False, _RECORDED_VIEW, True),
        (["other"], False, _RECORDED_VIEW, False),
        (None, False, _RECORDED_VIEW, False),
        (None, True, _RECORDED_VIEW, True),
        (["my-skill"], False, {"skills": ["my-skill"]}, False),
        (["my-skill"], False, None, False),
    ],
)
def test_pin_parent_view_only_where_the_item_can_share_it(monkeypatch, item_skills, authorization, recorded, expected_call) -> None:
    calls = []
    asked = []

    class Provider:
        supports_skill_view_pinning = True

        def can_preserve_skill_view(self, thread_id, *, user_id, view_signature):
            asked.append((thread_id, user_id, view_signature))
            return True

    def pin_thread_skill_view(storage, thread_id, revision, *, preserves, **kwargs):
        calls.append((thread_id, revision, kwargs))
        assert preserves(revision.view_signature) is True
        return "pin"

    monkeypatch.setattr(service_module, "pin_thread_skill_view", pin_thread_skill_view)
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: Provider())
    monkeypatch.setattr("deerflow.skills.storage.get_or_new_user_skill_storage", lambda *_args, **_kwargs: "storage")
    app_config = SimpleNamespace(authorization=SimpleNamespace(enabled=authorization))

    pinned = service_module.pin_parent_sandbox_skill_view(recorded, item_skills=item_skills, thread_id="thread-1", user_id="user-1", app_config=app_config, owner="item-1:w", holder="batch b", ttl_seconds=240)

    assert (pinned == "pin") is expected_call
    assert bool(calls) is expected_call
    if expected_call:
        assert calls[0][2]["skills"] == ("my-skill",)
        assert asked == [("thread-1", "user-1", "view")]


def test_pin_parent_view_only_on_a_provider_that_pins_views(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(service_module, "pin_thread_skill_view", lambda *args, **kwargs: calls.append(args) or "pin")
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: SimpleNamespace(supports_skill_view_pinning=False))
    app_config = SimpleNamespace(authorization=SimpleNamespace(enabled=False))

    pinned = service_module.pin_parent_sandbox_skill_view(_RECORDED_VIEW, item_skills=["my-skill"], thread_id="thread-1", user_id="user-1", app_config=app_config, owner="item-1:w", holder="batch b", ttl_seconds=240)

    assert pinned is None
    assert calls == []


@pytest.mark.asyncio
async def test_a_running_execution_keeps_its_view_pin_until_it_stops(monkeypatch) -> None:
    # The worker leaves (cancelled, lease lost) while the subagent still runs
    # on the lead's view: the pin must outlive the worker, not the run.
    registry = _Registry()
    registry.results["execution-1"] = SimpleNamespace(status=FakeStatus.RUNNING)
    _install_registry(monkeypatch, registry)
    service = SubagentBatchService(repository=SimpleNamespace(), config=SubagentBatchesConfig(poll_interval_seconds=0.1), runtime_config=SubagentRuntimeConfig())
    pin = _FakeViewPin()
    released_while = []
    pin.on_release = lambda: released_while.append(registry.results.get("execution-1"))

    assert service._release_execution("execution-1", view_pin=pin) is False
    assert pin.released == 0
    await _wait_until(lambda: pin.released == 1)

    assert registry.cancelled == ["execution-1"]
    assert released_while == [None]  # released after the run stopped and was removed

    # A run that ignores cancellation keeps the pin; it expires on its own.
    registry.results["execution-2"] = SimpleNamespace(status=FakeStatus.RUNNING)
    stubborn = _FakeViewPin()
    await service_module._release_when_terminal("execution-2", poll_seconds=0.01, max_wait_seconds=0.05, view_pin=stubborn)
    assert registry.forced == ["execution-2"]
    assert stubborn.released == 0


@pytest.mark.asyncio
async def test_a_terminal_execution_keeps_its_view_pin_until_teardown_ends(monkeypatch) -> None:
    # A hard timeout publishes the outcome before teardown ends; the worker
    # finalizes after the cleanup grace, but the sandbox still runs on the view.
    pin = _FakeViewPin()
    service, state = _view_pin_service(monkeypatch, pin=pin, shares_view=True)
    execution_done = threading.Event()
    state.result.execution_done_event = execution_done
    monkeypatch.setattr(service_module, "_TERMINAL_CLEANUP_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(service_module, "run_on_isolated_subagent_loop", asyncio.ensure_future)

    await asyncio.wait_for(_run_items(service), timeout=5)

    assert state.repository.finalized["succeeded"] is True
    await asyncio.sleep(0.2)
    assert pin.released == 0
    execution_done.set()
    await _wait_until(lambda: pin.released == 1)


@pytest.mark.asyncio
async def test_an_abandoned_execution_keeps_its_view_pin_until_teardown_ends(monkeypatch) -> None:
    registry = _Registry()
    execution_done = threading.Event()
    registry.results["execution-1"] = SimpleNamespace(status=FakeStatus.RUNNING, execution_done_event=execution_done)
    _install_registry(monkeypatch, registry)
    service = SubagentBatchService(repository=SimpleNamespace(), config=SubagentBatchesConfig(poll_interval_seconds=0.1), runtime_config=SubagentRuntimeConfig())
    pin = _FakeViewPin()

    assert service._release_execution("execution-1", view_pin=pin) is False
    await _wait_until(lambda: "execution-1" not in registry.results)  # cancelled and terminal
    await asyncio.sleep(0.2)
    assert pin.released == 0
    execution_done.set()
    await _wait_until(lambda: pin.released == 1)

    # Teardown that outlasts the wait keeps the pin; it expires on its own.
    stuck = SimpleNamespace(status=FakeStatus.TIMED_OUT, execution_done_event=threading.Event())
    stubborn = _FakeViewPin()
    await service_module._release_pin_after_teardown(stuck, stubborn, poll_seconds=0.01, max_wait_seconds=0.05)
    assert stubborn.released == 0


@pytest.mark.asyncio
async def test_release_waits_poll_within_their_deadline(monkeypatch) -> None:
    # The poll interval (up to 60 s) may exceed the whole wait (one lease).
    execution_done = threading.Event()
    torn_down = SimpleNamespace(status=FakeStatus.TIMED_OUT, execution_done_event=execution_done)
    pin = _FakeViewPin()
    threading.Timer(0.05, execution_done.set).start()
    await asyncio.wait_for(service_module._release_pin_after_teardown(torn_down, pin, poll_seconds=60, max_wait_seconds=0.3), timeout=2)
    assert pin.released == 1

    registry = _Registry()
    registry.results["execution-1"] = SimpleNamespace(status=FakeStatus.RUNNING)
    _install_registry(monkeypatch, registry)
    await asyncio.wait_for(service_module._release_when_terminal("execution-1", poll_seconds=60, max_wait_seconds=0.3), timeout=2)
    assert registry.forced == ["execution-1"]


def test_lifecycle_waits_poll_at_least_three_times_per_lease() -> None:
    assert service_module._lifecycle_poll_seconds(SubagentBatchesConfig(poll_interval_seconds=60, lease_seconds=10)) == pytest.approx(10 / 3)
    assert service_module._lifecycle_poll_seconds(SubagentBatchesConfig(poll_interval_seconds=0.5, lease_seconds=10)) == 0.5


@pytest.mark.asyncio
async def test_a_worker_cancelled_while_pinning_releases_the_pin_it_got(monkeypatch) -> None:
    started, finish = threading.Event(), threading.Event()
    pin = _FakeViewPin()

    def slow_pin(recorded, **_kwargs):
        started.set()
        finish.wait(5)
        return pin

    monkeypatch.setattr(service_module, "pin_parent_sandbox_skill_view", slow_pin)
    pinning = asyncio.create_task(service_module._pin_for_item(recorded=_RECORDED_VIEW))
    await asyncio.to_thread(started.wait, 5)
    pinning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pinning
    assert pin.released == 0

    finish.set()
    await _wait_until(lambda: pin.released == 1)


@pytest.mark.asyncio
async def test_run_once_does_not_spawn_tasks_when_stop_starts_during_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    claim_entered = asyncio.Event()
    release_claim = asyncio.Event()
    spawned: list[str] = []

    class _SlowClaimRepo:
        async def claim_continuations(self, **_kwargs):
            return []

        async def claim_items(self, **_kwargs):
            claim_entered.set()
            await release_claim.wait()
            return [{"id": "late-item", "batch": {"id": "batch-1"}}]

    service = SubagentBatchService(
        repository=_SlowClaimRepo(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(max_running=2),
    )

    async def fake_execute(item, *, lease_owner):
        spawned.append(item["id"])

    monkeypatch.setattr(service, "_execute_item", fake_execute)

    poll_task = asyncio.create_task(service.run_once(now=service_module.datetime.now(service_module.UTC)))
    await asyncio.wait_for(claim_entered.wait(), timeout=1)

    stop_task = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    release_claim.set()

    await asyncio.wait_for(poll_task, timeout=1)
    await asyncio.wait_for(stop_task, timeout=1)
    await asyncio.sleep(0)

    assert spawned == []
    assert service._executions == {}


@pytest.mark.asyncio
async def test_stop_drains_tasks_and_execution_ids_registered_after_initial_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    poller_entered = asyncio.Event()
    late_entered = asyncio.Event()
    late_cancelled = asyncio.Event()
    release_late = asyncio.Event()
    requested: list[str] = []

    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )

    async def late_item_work() -> None:
        late_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            late_cancelled.set()
            await release_late.wait()
            raise

    late_task: asyncio.Task[None] | None = None

    async def poller_spawning_during_cancel() -> None:
        nonlocal late_task
        poller_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            late_task = asyncio.create_task(late_item_work())
            service._executions["late-item"] = late_task
            service._execution_ids["late-item"] = "late-exec"
            await asyncio.wait_for(late_entered.wait(), timeout=1)
            raise

    monkeypatch.setattr(service, "_run", poller_spawning_during_cancel)
    monkeypatch.setattr(service_module, "request_cancel_background_task", requested.append)

    await service.start()
    await asyncio.wait_for(poller_entered.wait(), timeout=1)

    stop_task = asyncio.create_task(service.stop())
    await asyncio.wait_for(late_entered.wait(), timeout=1)
    try:
        await asyncio.wait_for(late_cancelled.wait(), timeout=1)
        assert not stop_task.done()
        assert requested == ["late-exec"]
    finally:
        release_late.set()
        if late_task is not None and not late_task.done():
            late_task.cancel()
        await asyncio.gather(stop_task, *(t for t in (late_task,) if t is not None), return_exceptions=True)

    assert late_task is not None and late_task.done()
    assert service._executions == {}
    assert service._execution_ids == {}


@pytest.mark.asyncio
async def test_execute_leased_item_skips_launch_if_stop_set_during_prelaunch_renew(monkeypatch: pytest.MonkeyPatch) -> None:
    launched: list[str] = []

    class _FakeExecutor:
        def __init__(self, **_kwargs):
            pass

        def execute_async(self, _prompt, *, task_id):
            launched.append(task_id)
            return f"exec-{task_id}"

    class _StopDuringRenewLease:
        owner = "owner-1"
        valid = True

        def __init__(self, svc: SubagentBatchService) -> None:
            self._svc = svc

        async def renew(self) -> bool:
            self._svc._stop.set()
            return True

    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
        app_config=SimpleNamespace(models=[SimpleNamespace(name="test-model")]),
    )

    async def fake_run_assembly(fn, *args, **kwargs):
        if fn.__name__ == "get_available_tools":
            return []
        return None

    monkeypatch.setattr(service_module, "run_assembly", fake_run_assembly)
    monkeypatch.setattr(service_module, "SubagentExecutor", _FakeExecutor)
    monkeypatch.setattr(
        service_module,
        "get_background_task_result",
        lambda _eid: SimpleNamespace(status=SimpleNamespace(is_terminal=False), execution_done_event=None),
    )
    monkeypatch.setattr(service_module, "request_cancel_background_task", lambda _eid: None)
    monkeypatch.setattr(service_module, "_schedule_release", lambda coro, **_kw: coro.close())

    item = {
        "id": "item-stop-race",
        "item_key": "k1",
        "prompt": "do work",
        "batch": {
            "id": "batch-1",
            "thread_id": "thread-1",
            "user_id": "user-1",
            "execution_spec": {
                "subagent_config": {
                    "name": "general-purpose",
                    "description": "test",
                    "system_prompt": "test",
                }
            },
        },
    }

    with pytest.raises(asyncio.CancelledError):
        await service._execute_leased_item(item, _StopDuringRenewLease(service))  # type: ignore[arg-type]

    assert launched == []


@pytest.mark.asyncio
async def test_check_acceptance_with_lease_drains_check_across_repeated_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    draining = asyncio.Event()
    release_drain = asyncio.Event()
    drained = asyncio.Event()

    async def slow_draining_check(*_args, **_kwargs):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            draining.set()
            await release_drain.wait()
            drained.set()
            raise

    class _ValidLease:
        valid = True

        async def renew(self) -> bool:
            return True

    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(lease_seconds=30),
        runtime_config=SubagentRuntimeConfig(),
        app_config=SimpleNamespace(),
    )
    monkeypatch.setattr(service_module, "check_batch_acceptance", slow_draining_check)

    item = {"acceptance_criteria": ["file:../outputs/report.md exists"], "batch": {"id": "b1", "thread_id": "t1", "user_id": "u1"}}
    runner = asyncio.create_task(
        service._check_acceptance_with_lease(item, SimpleNamespace(bash_executions=None), SimpleNamespace(), _ValidLease())  # type: ignore[arg-type]
    )
    await asyncio.sleep(0)
    runner.cancel()
    await asyncio.wait_for(draining.wait(), timeout=1)

    # Second cancellation while check is still draining its sandbox offload must not abort the drain.
    runner.cancel()
    await asyncio.sleep(0)
    try:
        assert not runner.done(), "acceptance check returned before sandbox offload finished draining"
        assert not drained.is_set()
    finally:
        release_drain.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner, timeout=1)
    assert drained.is_set()


@pytest.mark.asyncio
async def test_run_once_does_not_spawn_continuations_when_stop_starts_during_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    claim_entered = asyncio.Event()
    release_claim = asyncio.Event()
    spawned: list[str] = []
    claim_items_called = False

    class _SlowContinuationClaimRepo:
        async def claim_continuations(self, **_kwargs):
            claim_entered.set()
            await release_claim.wait()
            return [{"id": "late-batch", "user_id": "user-1"}]

        async def claim_items(self, **_kwargs):
            nonlocal claim_items_called
            claim_items_called = True
            return []

    async def fake_dispatch(_batch):
        return {"status": "dispatched"}

    service = SubagentBatchService(
        repository=_SlowContinuationClaimRepo(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(max_running=2),
        dispatch_continuation=fake_dispatch,
    )

    async def fake_continue(batch, owner):
        spawned.append(batch["id"])

    monkeypatch.setattr(service, "_continue_batch", fake_continue)

    poll_task = asyncio.create_task(service.run_once(now=service_module.datetime.now(service_module.UTC)))
    await asyncio.wait_for(claim_entered.wait(), timeout=1)

    stop_task = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    release_claim.set()

    await asyncio.wait_for(poll_task, timeout=1)
    await asyncio.wait_for(stop_task, timeout=1)
    await asyncio.sleep(0)

    assert spawned == []
    assert claim_items_called is False
    assert service._continuations == {}


@pytest.mark.asyncio
async def test_stop_drains_continuations_registered_after_initial_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    poller_entered = asyncio.Event()
    late_entered = asyncio.Event()
    late_cancelled = asyncio.Event()
    release_late = asyncio.Event()

    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )

    async def late_continuation_work() -> None:
        late_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            late_cancelled.set()
            await release_late.wait()
            raise

    late_task: asyncio.Task[None] | None = None

    async def poller_spawning_late_continuation() -> None:
        nonlocal late_task
        poller_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            late_task = asyncio.create_task(late_continuation_work())
            service._continuations["late-batch"] = late_task
            await asyncio.wait_for(late_entered.wait(), timeout=1)
            raise

    monkeypatch.setattr(service, "_run", poller_spawning_late_continuation)

    await service.start()
    await asyncio.wait_for(poller_entered.wait(), timeout=1)

    stop_task = asyncio.create_task(service.stop())
    await asyncio.wait_for(late_entered.wait(), timeout=1)
    try:
        await asyncio.wait_for(late_cancelled.wait(), timeout=1)
        assert not stop_task.done()
    finally:
        release_late.set()
        if late_task is not None and not late_task.done():
            late_task.cancel()
        await asyncio.gather(stop_task, *(t for t in (late_task,) if t is not None), return_exceptions=True)

    assert late_task is not None and late_task.done()
    assert service._continuations == {}


@pytest.mark.asyncio
async def test_stop_cancels_each_tracked_task_only_once_so_pin_release_completes(monkeypatch: pytest.MonkeyPatch) -> None:
    poller_entered = asyncio.Event()
    item_entered = asyncio.Event()
    pin_release_started = threading.Event()
    allow_pin_release = threading.Event()
    pin_release_finished = threading.Event()
    cancel_count = 0

    class _BlockingViewPin:
        def release(self) -> None:
            pin_release_started.set()
            allow_pin_release.wait(5)
            pin_release_finished.set()

    pin = _BlockingViewPin()
    service = SubagentBatchService(
        repository=SimpleNamespace(),
        config=SubagentBatchesConfig(),
        runtime_config=SubagentRuntimeConfig(),
    )

    async def item_holding_pin() -> None:
        nonlocal cancel_count
        item_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancel_count += 1
            try:
                await service_module._release_view_pin(pin)  # type: ignore[arg-type]
            except asyncio.CancelledError:
                cancel_count += 1
                raise
            raise

    async def slow_cancel_poller() -> None:
        poller_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # Give item_holding_pin time to enter _release_view_pin before poller exits.
            await asyncio.to_thread(pin_release_started.wait, 5)
            raise

    monkeypatch.setattr(service, "_run", slow_cancel_poller)

    await service.start()
    await asyncio.wait_for(poller_entered.wait(), timeout=1)

    item_task = asyncio.create_task(item_holding_pin())
    service._executions["item-1"] = item_task
    await asyncio.wait_for(item_entered.wait(), timeout=1)

    stop_task = asyncio.create_task(service.stop())
    await asyncio.to_thread(pin_release_started.wait, 5)
    for _ in range(5):
        await asyncio.sleep(0)

    try:
        assert not stop_task.done(), "stop() returned early while _release_view_pin was still running"
        assert not pin_release_finished.is_set()
        assert cancel_count == 1
    finally:
        allow_pin_release.set()
        await asyncio.wait_for(stop_task, timeout=2)

    assert pin_release_finished.is_set()
    assert item_task.done()
    assert cancel_count == 1


@pytest.mark.asyncio
async def test_run_once_shutdown_fence_requeues_unstarted_sqlite_claims_preserving_attempt_budget(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    from support.subagent_batches import create_batch, item_state

    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.subagent_batches import SubagentBatchRepository

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sessions = get_session_factory()
        repo = SubagentBatchRepository(sessions)
        await create_batch(repo, count=1, max_live=1, max_running=1, max_attempts=1)

        claim_committed = asyncio.Event()
        release_claim = asyncio.Event()
        real_claim_items = repo.claim_items
        spawned: list[str] = []

        async def slow_after_commit_claim_items(**kwargs):
            claimed = await real_claim_items(**kwargs)
            claim_committed.set()
            await release_claim.wait()
            return claimed

        monkeypatch.setattr(repo, "claim_items", slow_after_commit_claim_items)

        service = SubagentBatchService(
            repository=repo,
            config=SubagentBatchesConfig(lease_seconds=30),
            runtime_config=SubagentRuntimeConfig(max_running=1),
        )

        async def fake_execute(item, *, lease_owner):
            spawned.append(item["id"])

        monkeypatch.setattr(service, "_execute_item", fake_execute)

        t0 = datetime.now(UTC)
        poll_task = asyncio.create_task(service.run_once(now=t0))
        await asyncio.wait_for(claim_committed.wait(), timeout=2)

        stop_task = asyncio.create_task(service.stop())
        await asyncio.sleep(0)
        release_claim.set()

        await asyncio.wait_for(poll_task, timeout=2)
        await asyncio.wait_for(stop_task, timeout=2)

        assert spawned == []
        assert service._executions == {}

        items = await repo.list_items("batch-1", user_id="user-1", offset=0, limit=10)
        assert len(items) == 1
        item_id = items[0]["id"]
        state = await item_state(sessions, item_id)
        assert state["status"] == "queued"
        assert state["attempt"] == 0
        assert state["lease_owner"] is None

        # Even past the original lease expiry, the item must remain claimable (not failed).
        reclaimed = await real_claim_items(
            now=t0 + timedelta(seconds=60),
            lease_owner="worker-2",
            lease_seconds=30,
            limit=1,
        )
        assert [c["id"] for c in reclaimed] == [item_id]
        assert reclaimed[0]["attempt"] == 1
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_execute_leased_item_shutdown_fence_requeues_unstarted_sqlite_claim(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    from support.subagent_batches import create_batch, item_state

    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.subagent_batches import SubagentBatchRepository

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sessions = get_session_factory()
        repo = SubagentBatchRepository(sessions)
        await create_batch(repo, count=1, max_live=1, max_running=1, max_attempts=1)

        t0 = datetime.now(UTC)
        claimed = await repo.claim_items(now=t0, lease_owner="worker-1", lease_seconds=30, limit=1)
        assert len(claimed) == 1
        item = claimed[0]

        launched: list[str] = []

        class _FakeExecutor:
            def __init__(self, **_kwargs):
                pass

            def execute_async(self, _prompt, *, task_id):
                launched.append(task_id)
                return f"exec-{task_id}"

        class _StopDuringRenewLease:
            owner = "worker-1"
            valid = True

            def __init__(self, svc: SubagentBatchService) -> None:
                self._svc = svc

            async def renew(self) -> bool:
                self._svc._stop.set()
                return True

        service = SubagentBatchService(
            repository=repo,
            config=SubagentBatchesConfig(lease_seconds=30),
            runtime_config=SubagentRuntimeConfig(),
            app_config=SimpleNamespace(models=[SimpleNamespace(name="test-model")]),
        )

        async def fake_run_assembly(fn, *args, **kwargs):
            if fn.__name__ == "get_available_tools":
                return []
            return None

        monkeypatch.setattr(service_module, "run_assembly", fake_run_assembly)
        monkeypatch.setattr(service_module, "SubagentExecutor", _FakeExecutor)

        with pytest.raises(asyncio.CancelledError):
            await service._execute_leased_item(item, _StopDuringRenewLease(service))  # type: ignore[arg-type]

        assert launched == []
        state = await item_state(sessions, item["id"])
        assert state["status"] == "queued"
        assert state["attempt"] == 0
        assert state["lease_owner"] is None

        reclaimed = await repo.claim_items(
            now=t0 + timedelta(seconds=60),
            lease_owner="worker-2",
            lease_seconds=30,
            limit=1,
        )
        assert [c["id"] for c in reclaimed] == [item["id"]]
        assert reclaimed[0]["attempt"] == 1
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_start_stop_after_commit_requeues_unstarted_sqlite_claims_preserving_attempt_budget(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import event
    from sqlalchemy.orm import Session
    from support.subagent_batches import create_batch, item_state

    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.subagent_batches import SubagentBatchRepository

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    sessions = get_session_factory()
    stop_task: asyncio.Task[None] | None = None
    stop_scheduled = asyncio.Event()
    armed = False
    spawned: list[str] = []

    def on_after_commit(_session) -> None:
        nonlocal armed, stop_task
        if not armed:
            return
        armed = False
        stop_task = asyncio.create_task(service.stop())
        stop_scheduled.set()

    event.listen(Session, "after_commit", on_after_commit)
    try:
        repo = SubagentBatchRepository(sessions)
        await create_batch(repo, count=1, max_live=1, max_running=1, max_attempts=1)

        service = SubagentBatchService(
            repository=repo,
            config=SubagentBatchesConfig(lease_seconds=30, poll_interval_seconds=60),
            runtime_config=SubagentRuntimeConfig(max_running=1),
        )

        async def fake_execute(item, *, lease_owner):
            spawned.append(item["id"])

        monkeypatch.setattr(service, "_execute_item", fake_execute)

        armed = True
        await service.start()
        await asyncio.wait_for(stop_scheduled.wait(), timeout=2)
        assert stop_task is not None
        await asyncio.wait_for(stop_task, timeout=2)

        assert spawned == []
        assert service._executions == {}

        items = await repo.list_items("batch-1", user_id="user-1", offset=0, limit=10)
        assert len(items) == 1
        item_id = items[0]["id"]
        state = await item_state(sessions, item_id)
        assert state["status"] == "queued"
        assert state["attempt"] == 0
        assert state["lease_owner"] is None

        reclaimed = await repo.claim_items(
            now=datetime.now(UTC) + timedelta(seconds=60),
            lease_owner="worker-2",
            lease_seconds=30,
            limit=1,
        )
        assert [c["id"] for c in reclaimed] == [item_id]
        assert reclaimed[0]["attempt"] == 1
    finally:
        event.remove(Session, "after_commit", on_after_commit)
        if stop_task is not None and not stop_task.done():
            await asyncio.gather(stop_task, return_exceptions=True)
        await close_engine()


@pytest.mark.asyncio
async def test_start_stop_after_commit_releases_unstarted_sqlite_continuation(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    from sqlalchemy import event
    from sqlalchemy.orm import Session
    from support.subagent_batches import create_batch, finalize_item

    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.subagent_batches import SubagentBatchRepository

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    sessions = get_session_factory()
    stop_task: asyncio.Task[None] | None = None
    stop_scheduled = asyncio.Event()
    armed = False
    dispatched: list[str] = []

    def on_after_commit(_session) -> None:
        nonlocal armed, stop_task
        if not armed:
            return
        armed = False
        stop_task = asyncio.create_task(service.stop())
        stop_scheduled.set()

    event.listen(Session, "after_commit", on_after_commit)
    try:
        repo = SubagentBatchRepository(sessions)
        await create_batch(
            repo,
            count=1,
            max_live=1,
            max_running=1,
            max_attempts=1,
            continuation={"mode": "auto"},
        )
        claimed = await repo.claim_items(now=datetime.now(UTC), lease_owner="worker-0", lease_seconds=30, limit=1)
        assert len(claimed) == 1
        assert await finalize_item(repo, claimed[0]["id"], owner="worker-0", succeeded=True)

        async def fake_dispatch(batch):
            dispatched.append(batch["id"])
            return {"status": "dispatched"}

        service = SubagentBatchService(
            repository=repo,
            config=SubagentBatchesConfig(lease_seconds=30, poll_interval_seconds=60),
            runtime_config=SubagentRuntimeConfig(max_running=1),
            dispatch_continuation=fake_dispatch,
        )

        armed = True
        await service.start()
        await asyncio.wait_for(stop_scheduled.wait(), timeout=2)
        assert stop_task is not None
        await asyncio.wait_for(stop_task, timeout=2)

        assert dispatched == []
        assert service._continuations == {}
        batch = await repo.get_batch("batch-1", user_id="user-1")
        assert batch is not None
        assert batch["continuation_status"] == "pending"
    finally:
        event.remove(Session, "after_commit", on_after_commit)
        if stop_task is not None and not stop_task.done():
            await asyncio.gather(stop_task, return_exceptions=True)
        await close_engine()


@pytest.mark.asyncio
async def test_stop_drains_direct_run_once_claim_and_fences_stale_pass_across_restart(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    from support.subagent_batches import create_batch, item_state

    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.subagent_batches import SubagentBatchRepository

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sessions = get_session_factory()
        repo = SubagentBatchRepository(sessions)
        await create_batch(repo, count=1, max_live=1, max_running=1, max_attempts=1)

        claim_committed = asyncio.Event()
        release_claim = asyncio.Event()
        real_claim_items = repo.claim_items
        spawned: list[str] = []

        async def slow_claim_items(**kwargs):
            claimed = await real_claim_items(**kwargs)
            claim_committed.set()
            await release_claim.wait()
            return claimed

        monkeypatch.setattr(repo, "claim_items", slow_claim_items)

        service = SubagentBatchService(
            repository=repo,
            config=SubagentBatchesConfig(lease_seconds=30, poll_interval_seconds=60),
            runtime_config=SubagentRuntimeConfig(max_running=1),
        )

        async def fake_execute(item, *, lease_owner):
            spawned.append(item["id"])

        monkeypatch.setattr(service, "_execute_item", fake_execute)

        t0 = datetime.now(UTC)
        poll_task = asyncio.create_task(service.run_once(now=t0))
        await asyncio.wait_for(claim_committed.wait(), timeout=2)

        stop_task = asyncio.create_task(service.stop())
        for _ in range(5):
            await asyncio.sleep(0)

        try:
            assert not stop_task.done(), "stop() returned while direct run_once() claim was still active"
            with pytest.raises(RuntimeError, match="before stop completes"):
                await service.start()
        finally:
            release_claim.set()

        await asyncio.wait_for(poll_task, timeout=2)
        await asyncio.wait_for(stop_task, timeout=2)

        assert spawned == []
        assert service._executions == {}

        items = await repo.list_items("batch-1", user_id="user-1", offset=0, limit=10)
        assert len(items) == 1
        item_id = items[0]["id"]
        state = await item_state(sessions, item_id)
        assert state["status"] == "queued"
        assert state["attempt"] == 0
        assert state["lease_owner"] is None

        # After stop drains the direct pass, restarting works cleanly and the item is reclaimable.
        reclaimed = await real_claim_items(
            now=t0 + timedelta(seconds=60),
            lease_owner="worker-2",
            lease_seconds=30,
            limit=1,
        )
        assert [c["id"] for c in reclaimed] == [item_id]
        assert reclaimed[0]["attempt"] == 1
    finally:
        await close_engine()


@pytest.mark.asyncio
@pytest.mark.parametrize("block_on_call", [1, 2], ids=["lease_aenter", "prelaunch_renew"])
async def test_stop_while_prelaunch_lease_renew_blocked_requeues_unstarted_sqlite_claim(
    block_on_call: int,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from support.subagent_batches import create_batch, item_state

    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
    from deerflow.persistence.subagent_batches import SubagentBatchRepository

    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)))
    try:
        sessions = get_session_factory()
        repo = SubagentBatchRepository(sessions)
        await create_batch(repo, count=1, max_live=1, max_running=1, max_attempts=1)

        t0 = datetime.now(UTC)
        claimed = await repo.claim_items(now=t0, lease_owner="worker-1", lease_seconds=30, limit=1)
        assert len(claimed) == 1
        item = claimed[0]

        renew_entered = asyncio.Event()
        renew_calls = 0
        real_renew = repo.renew_item_lease
        launched: list[str] = []

        async def blocking_renew_item_lease(*args, **kwargs):
            nonlocal renew_calls
            renew_calls += 1
            if renew_calls == block_on_call:
                renew_entered.set()
                await asyncio.Future()
            return await real_renew(*args, **kwargs)

        monkeypatch.setattr(repo, "renew_item_lease", blocking_renew_item_lease)

        class _FakeExecutor:
            def __init__(self, **_kwargs):
                pass

            def execute_async(self, _prompt, *, task_id):
                launched.append(task_id)
                return f"exec-{task_id}"

        service = SubagentBatchService(
            repository=repo,
            config=SubagentBatchesConfig(lease_seconds=30),
            runtime_config=SubagentRuntimeConfig(),
            app_config=SimpleNamespace(models=[SimpleNamespace(name="test-model")]),
        )

        async def fake_run_assembly(fn, *args, **kwargs):
            if fn.__name__ == "get_available_tools":
                return []
            return None

        monkeypatch.setattr(service_module, "run_assembly", fake_run_assembly)
        monkeypatch.setattr(service_module, "SubagentExecutor", _FakeExecutor)

        item_task = asyncio.create_task(service._execute_item(item, lease_owner="worker-1"))
        service._executions[item["id"]] = item_task

        await asyncio.wait_for(renew_entered.wait(), timeout=2)
        await asyncio.wait_for(service.stop(), timeout=2)

        assert item_task.done()
        assert launched == []

        state = await item_state(sessions, item["id"])
        assert state["status"] == "queued"
        assert state["attempt"] == 0
        assert state["lease_owner"] is None

        reclaimed = await repo.claim_items(
            now=t0 + timedelta(seconds=60),
            lease_owner="worker-2",
            lease_seconds=30,
            limit=1,
        )
        assert [c["id"] for c in reclaimed] == [item["id"]]
        assert reclaimed[0]["attempt"] == 1
    finally:
        await close_engine()
