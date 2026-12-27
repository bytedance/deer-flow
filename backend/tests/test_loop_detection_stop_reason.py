"""Integration tests: verify that guard middlewares write ``stop_reason`` to
``runtime.context`` and the worker surfaces it on the run record (#4176).

The lead worker calls ``agent.astream()``. During streaming, guard
middlewares (loop detection, token budget) may detect a cap and write
``stop_reason`` into ``runtime.context``. After streaming completes, the
worker reads ``runtime.context["stop_reason"]`` and persists it.

The key invariant: the middleware's ``runtime.context`` IS the worker's
``runtime.context`` — LangGraph surfaces the same dict — so the worker
sees whatever the middleware wrote.

These tests exercise that invariant end-to-end, using real middleware
instances (not hand-written simulations of the write) driven inside
``astream`` to prove the full middleware→context→worker pipeline.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from deerflow.runtime import RunContext, RunManager, RunStatus
from deerflow.runtime.runs.worker import run_agent


@pytest.mark.asyncio
async def test_worker_surfaces_stop_reason_from_loop_detection():
    """The worker persists ``stop_reason=loop_capped`` when the real
    LoopDetectionMiddleware triggers a hard stop during streaming."""
    from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware

    run_manager = RunManager()
    record = await run_manager.create("thread-1")

    mw = LoopDetectionMiddleware(warn_threshold=1, hard_limit=3, window_size=5)
    captured_runtime: list[Any] = [None]

    class DummyAgent:
        metadata: dict[str, Any] = {"model_name": "test-model"}

        async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
            runtime = ((config or {}).get("configurable") or {}).get("__pregel_runtime")
            assert runtime is not None, "LangGraph Runtime must be in configurable"
            captured_runtime[0] = runtime

            # Drive the real middleware to a hard stop with repeated identical
            # tool calls.  With hard_limit=3, the 3rd identical call fires the
            # hard stop, triggering the runtime.context write.
            tool_calls = [{"name": "bash", "args": {"command": "ls"}, "id": "c1", "type": "tool_call"}]
            for _ in range(2):
                mw._apply({"messages": [AIMessage(content="", tool_calls=tool_calls)]}, runtime)
            # 3rd call — hard stop fires here.
            mw._apply({"messages": [AIMessage(content="", tool_calls=tool_calls)]}, runtime)

            yield {"messages": [AIMessage(content="Done.")]}

    bridge = AsyncMock()
    bridge.publish = AsyncMock()
    bridge.publish_end = AsyncMock()
    bridge.cleanup = AsyncMock()

    def factory(*, config):
        return DummyAgent()

    await run_agent(
        bridge,
        run_manager,
        record,
        ctx=RunContext(checkpointer=None),
        agent_factory=factory,
        graph_input={"messages": []},
        config={},
    )

    # Prove runtime object identity: the DummyAgent captured the same Runtime
    # object the worker reads from; if LangGraph's merge created a copy, the
    # worker would see a different context dict and stop_reason would be None.
    assert captured_runtime[0] is not None, "DummyAgent never captured runtime"
    runtime_ctx = captured_runtime[0].context
    assert isinstance(runtime_ctx, dict)
    assert runtime_ctx.get("stop_reason") == "loop_capped", "The runtime the DummyAgent wrote to is the same one the worker read from"

    fetched = await run_manager.get(record.run_id)
    assert fetched is not None
    assert fetched.status == RunStatus.success
    assert fetched.stop_reason == "loop_capped"


@pytest.mark.asyncio
async def test_worker_surfaces_stop_reason_from_token_budget():
    """The worker persists ``stop_reason=token_capped`` when the real
    TokenBudgetMiddleware triggers a hard stop during streaming."""
    from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
    from deerflow.config.token_budget_config import TokenBudgetConfig

    run_manager = RunManager()
    record = await run_manager.create("thread-1")
    # Use a moderate budget with hard_stop_threshold=0.0 so even
    # modest usage triggers the hard stop immediately.
    config = TokenBudgetConfig(
        enabled=True,
        max_tokens=1000,
        hard_stop_threshold=0.0,
        warn_threshold=0.0,
    )
    mw = TokenBudgetMiddleware(config=config)
    captured_runtime: list[Any] = [None]

    class DummyAgent:
        metadata: dict[str, Any] = {"model_name": "test-model"}

        async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
            runtime = ((config or {}).get("configurable") or {}).get("__pregel_runtime")
            assert runtime is not None, "LangGraph Runtime must be in configurable"
            captured_runtime[0] = runtime

            # Feed a single AIMessage with token usage that exceeds the budget.
            msg = AIMessage(
                id="msg-budget",
                content="hello",
                usage_metadata={"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
            )
            mw._apply({"messages": [msg]}, runtime)

            yield {"messages": [AIMessage(content="Budget exceeded, wrapping up.")]}

    bridge = AsyncMock()
    bridge.publish = AsyncMock()
    bridge.publish_end = AsyncMock()
    bridge.cleanup = AsyncMock()

    def factory(*, config):
        return DummyAgent()

    await run_agent(
        bridge,
        run_manager,
        record,
        ctx=RunContext(checkpointer=None),
        agent_factory=factory,
        graph_input={"messages": []},
        config={},
    )
    # Prove runtime object identity (same rationale as the loop-detection test).
    assert captured_runtime[0] is not None, "DummyAgent never captured runtime"
    runtime_ctx = captured_runtime[0].context
    assert isinstance(runtime_ctx, dict)
    assert runtime_ctx.get("stop_reason") == "token_capped"

    fetched = await run_manager.get(record.run_id)
    assert fetched is not None
    assert fetched.status == RunStatus.success
    assert fetched.stop_reason == "token_capped"


@pytest.mark.asyncio
async def test_worker_surfaces_stop_reason_from_safety_finish_reason():
    """The worker persists ``stop_reason=safety_capped`` when the real
    SafetyFinishReasonMiddleware strips tool_calls on a safety termination."""
    from unittest.mock import MagicMock

    from deerflow.agents.middlewares.safety_finish_reason_middleware import SafetyFinishReasonMiddleware
    from deerflow.agents.middlewares.safety_termination_detectors import SafetyTermination

    # A detector that always fires, simulating any provider safety signal.
    always_detector = MagicMock()
    always_detector.name = "test-always-fire"
    always_detector.detect.return_value = SafetyTermination(
        detector="test-always-fire",
        reason_field="finish_reason",
        reason_value="content_filter",
    )
    mw = SafetyFinishReasonMiddleware(detectors=[always_detector])
    captured_runtime: list[Any] = [None]

    class DummyAgent:
        metadata: dict[str, Any] = {"model_name": "test-model"}

        async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
            runtime = ((config or {}).get("configurable") or {}).get("__pregel_runtime")
            assert runtime is not None
            captured_runtime[0] = runtime

            # Feed an AIMessage with tool_calls so the middleware triggers.
            msg = AIMessage(
                content="I can't do that.",
                tool_calls=[{"name": "bash", "args": {}, "id": "c1", "type": "tool_call"}],
                response_metadata={"finish_reason": "content_filter"},
            )
            mw._apply({"messages": [msg]}, runtime)

            yield {"messages": [AIMessage(content="Safety filter triggered.")]}

    run_manager = RunManager()
    record = await run_manager.create("thread-1")
    bridge = AsyncMock()
    bridge.publish = AsyncMock()
    bridge.publish_end = AsyncMock()
    bridge.cleanup = AsyncMock()

    await run_agent(
        bridge,
        run_manager,
        record,
        ctx=RunContext(checkpointer=None),
        agent_factory=lambda *, config: DummyAgent(),
        graph_input={"messages": []},
        config={},
    )

    assert captured_runtime[0] is not None
    assert captured_runtime[0].context.get("stop_reason") == "safety_capped"

    fetched = await run_manager.get(record.run_id)
    assert fetched is not None
    assert fetched.status == RunStatus.success
    assert fetched.stop_reason == "safety_capped"


@pytest.mark.asyncio
async def test_worker_surfaces_stop_reason_from_model_length_finish_reason():
    """The worker persists ``stop_reason=model_length_capped`` when the
    provider caps a terminal assistant response with ``finish_reason=length``."""
    from deerflow.agents.middlewares.model_length_finish_reason_middleware import ModelLengthFinishReasonMiddleware

    mw = ModelLengthFinishReasonMiddleware()
    captured_runtime: list[Any] = [None]

    class DummyAgent:
        metadata: dict[str, Any] = {"model_name": "test-model"}

        async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
            runtime = ((config or {}).get("configurable") or {}).get("__pregel_runtime")
            assert runtime is not None
            captured_runtime[0] = runtime

            msg = AIMessage(
                content=('<tool_call><invoke name="write_file"><path>/mnt/user-data/outputs/report.md</path><content># partial'),
                tool_calls=[],
                invalid_tool_calls=[],
                response_metadata={"finish_reason": "length"},
            )
            mw._apply({"messages": [msg]}, runtime)

            yield {"messages": [msg]}

    run_manager = RunManager()
    record = await run_manager.create("thread-1")
    bridge = AsyncMock()
    bridge.publish = AsyncMock()
    bridge.publish_end = AsyncMock()
    bridge.cleanup = AsyncMock()

    await run_agent(
        bridge,
        run_manager,
        record,
        ctx=RunContext(checkpointer=None),
        agent_factory=lambda *, config: DummyAgent(),
        graph_input={"messages": []},
        config={},
    )

    assert captured_runtime[0] is not None
    assert captured_runtime[0].context.get("stop_reason") == "model_length_capped"

    fetched = await run_manager.get(record.run_id)
    assert fetched is not None
    assert fetched.status == RunStatus.success
    assert fetched.stop_reason == "model_length_capped"


@pytest.mark.asyncio
async def test_worker_surfaces_stop_reason_from_subagent_limit():
    """The worker persists ``stop_reason=subagent_limit_capped`` when the
    real SubagentLimitMiddleware hits the total per-run cap."""
    from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware

    # max_total=1: first delegation exhausts the cap.
    mw = SubagentLimitMiddleware(max_concurrent=3, max_total=1)
    captured_runtime: list[Any] = [None]

    class DummyAgent:
        metadata: dict[str, Any] = {"model_name": "test-model"}

        async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
            runtime = ((config or {}).get("configurable") or {}).get("__pregel_runtime")
            assert runtime is not None
            captured_runtime[0] = runtime

            run_id = runtime.context.get("run_id")
            # Simulate one prior delegation so remaining_total = 0.
            state: dict[str, Any] = {
                "messages": [
                    AIMessage(
                        content="Delegating...",
                        tool_calls=[{"name": "task", "args": {"subagent_type": "general-purpose"}, "id": "c1", "type": "tool_call"}],
                    )
                ],
                "delegations": [{"id": "prior-delegation", "run_id": run_id}],
            }
            mw._truncate_task_calls(state, runtime)

            yield {"messages": [AIMessage(content="Subagent limit reached.")]}

    run_manager = RunManager()
    record = await run_manager.create("thread-1")
    bridge = AsyncMock()
    bridge.publish = AsyncMock()
    bridge.publish_end = AsyncMock()
    bridge.cleanup = AsyncMock()

    await run_agent(
        bridge,
        run_manager,
        record,
        ctx=RunContext(checkpointer=None),
        agent_factory=lambda *, config: DummyAgent(),
        graph_input={"messages": []},
        config={},
    )

    assert captured_runtime[0] is not None
    assert captured_runtime[0].context.get("stop_reason") == "subagent_limit_capped"

    fetched = await run_manager.get(record.run_id)
    assert fetched is not None
    assert fetched.status == RunStatus.success
    assert fetched.stop_reason == "subagent_limit_capped"


def test_stop_reason_precedence_prevents_lower_or_equal_tier_overwrite():
    """Higher-severity guard caps outrank lower-severity ones; equal-tier caps
    keep the first write."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
    from deerflow.agents.middlewares.model_length_finish_reason_middleware import ModelLengthFinishReasonMiddleware
    from deerflow.agents.middlewares.safety_finish_reason_middleware import SafetyFinishReasonMiddleware
    from deerflow.agents.middlewares.safety_termination_detectors import SafetyTermination
    from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware
    from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
    from deerflow.config.token_budget_config import TokenBudgetConfig

    # 1. Non-terminal subagent_limit_capped -> upgraded by safety_capped -> upgraded by token_capped.
    ctx: dict[str, Any] = {"thread_id": "t-1", "run_id": "r-1"}
    runtime = SimpleNamespace(context=ctx)

    subagent_mw = SubagentLimitMiddleware(max_concurrent=3, max_total=1)
    subagent_mw._truncate_task_calls(
        {
            "messages": [AIMessage(content="", tool_calls=[{"name": "task", "args": {}, "id": "c1", "type": "tool_call"}])],
            "delegations": [{"id": "prior", "run_id": "r-1"}],
        },
        runtime,
    )
    assert ctx["stop_reason"] == "subagent_limit_capped"

    always_detector = MagicMock()
    always_detector.name = "test-safety"
    always_detector.detect.return_value = SafetyTermination(detector="test-safety", reason_field="finish_reason", reason_value="content_filter")
    safety_mw = SafetyFinishReasonMiddleware(detectors=[always_detector])
    safety_mw._apply({"messages": [AIMessage(content="", response_metadata={"finish_reason": "content_filter"})]}, runtime)
    assert ctx["stop_reason"] == "safety_capped"

    # Equal-tier provider cap (model_length_capped) preserves earlier safety_capped.
    length_mw = ModelLengthFinishReasonMiddleware()
    length_mw._apply({"messages": [AIMessage(content="partial", response_metadata={"finish_reason": "length"})]}, runtime)
    assert ctx["stop_reason"] == "safety_capped"

    # Run-level hard stop (token_capped) upgrades provider cap.
    token_mw = TokenBudgetMiddleware(TokenBudgetConfig(enabled=True, max_tokens=1000, hard_stop_threshold=0.0, warn_threshold=0.0))
    token_mw._apply(
        {"messages": [AIMessage(id="m1", content="hi", usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110})]},
        runtime,
    )
    assert ctx["stop_reason"] == "token_capped"

    # Lower-tier and equal-tier guards must not overwrite token_capped.
    subagent_mw._truncate_task_calls(
        {
            "messages": [AIMessage(content="", tool_calls=[{"name": "task", "args": {}, "id": "c2", "type": "tool_call"}])],
            "delegations": [{"id": "prior", "run_id": "r-1"}],
        },
        runtime,
    )
    assert ctx["stop_reason"] == "token_capped"

    safety_mw._apply({"messages": [AIMessage(content="", response_metadata={"finish_reason": "content_filter"})]}, runtime)
    assert ctx["stop_reason"] == "token_capped"

    loop_mw = LoopDetectionMiddleware(warn_threshold=1, hard_limit=2, window_size=5)
    tool_calls = [{"name": "bash", "args": {"command": "ls"}, "id": "c3", "type": "tool_call"}]
    loop_mw._apply({"messages": [AIMessage(content="", tool_calls=tool_calls)]}, runtime)
    loop_mw._apply({"messages": [AIMessage(content="", tool_calls=tool_calls)]}, runtime)
    assert ctx["stop_reason"] == "token_capped"


@pytest.mark.parametrize(
    ("existing", "candidate", "expected"),
    [
        (None, "extension_capped", True),
        ("extension_capped", "subagent_limit_capped", False),
        ("extension_capped", "model_length_capped", True),
        ("extension_capped", "loop_capped", True),
        ("subagent_limit_capped", "extension_capped", False),
        ("safety_capped", "extension_capped", False),
        ("token_capped", "extension_capped", False),
        ("extension_capped", "other_extension_capped", False),
    ],
)
def test_unknown_stop_reason_has_lowest_priority_and_keeps_first_on_ties(existing, candidate, expected):
    from deerflow.runtime.runs.schemas import should_stamp_stop_reason

    context = {} if existing is None else {"stop_reason": existing}
    assert should_stamp_stop_reason(context, candidate) is expected
