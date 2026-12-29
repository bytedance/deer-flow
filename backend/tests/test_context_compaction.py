from __future__ import annotations

from types import SimpleNamespace
from typing import Annotated, NotRequired, TypedDict
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph._internal._constants import NULL_TASK_ID
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.message import add_messages
from langgraph.types import Overwrite

from app.gateway import services as gateway_services
from deerflow.agents.middlewares.summarization_middleware import SummaryGenerationError
from deerflow.runtime import context_compaction
from deerflow.runtime.checkpoint_state import CheckpointStateAccessor
from deerflow.runtime.context_compaction import ContextCompactionFailed, ContextCompactionPendingWork, compact_thread_context
from deerflow.runtime.context_keys import CHECKPOINT_AGENT_NAME_METADATA_KEY, DEFAULT_AGENT_NAME_METADATA_VALUE


class _FakeAccessor:
    def __init__(self, values: dict, *, metadata: dict | None = None) -> None:
        self.snapshot = SimpleNamespace(
            values=values,
            config={
                "configurable": {
                    "thread_id": "thread-1",
                    "checkpoint_id": "ckpt-old",
                    "checkpoint_ns": "",
                }
            },
            metadata=metadata if metadata is not None else {"step": 4, "created_at": "2026-07-06T00:00:00+00:00"},
        )
        self.update_args = None

    async def aget(self, _config):
        return self.snapshot

    async def aget_tuple(self, _config):
        # Mirror CheckpointStateAccessor.aget_tuple: raw checkpoint tuple with
        # channel_values. The stub thread is idle, so no __pregel_tasks entry.
        return SimpleNamespace(checkpoint={"channel_values": dict(self.snapshot.values)})

    async def aupdate(self, config, values, *, as_node=None):
        self.update_args = (config, values, as_node)
        return {
            "configurable": {
                "thread_id": config["configurable"]["thread_id"],
                "checkpoint_ns": "",
                "checkpoint_id": "ckpt-compacted",
            }
        }


class _FakeCompactionMiddleware:
    def __init__(self, *, should_compact: bool = True) -> None:
        self.should_compact = should_compact
        self.prepare_calls = 0
        self.runtime_contexts: list[dict] = []

    def _prepare_compaction(self, state, *, force=False):
        self.prepare_calls += 1
        if not self.should_compact:
            return None
        return (state["messages"][:-1], state["messages"][-1:], state.get("summary_text"), 123)

    async def acompact_state(self, state, runtime, *, force=False, raise_on_failure=False):
        self.runtime_contexts.append(dict(runtime.context))
        prepared = self._prepare_compaction(state, force=force)
        if prepared is None:
            return None
        messages_to_summarize, preserved_messages, _previous_summary, total_tokens = prepared
        return SimpleNamespace(
            summary_text="COMPRESSED SUMMARY",
            messages_to_summarize=tuple(messages_to_summarize),
            preserved_messages=tuple(preserved_messages),
            total_tokens=total_tokens,
        )


class _PreserveAIMiddleware(_FakeCompactionMiddleware):
    """Keep the assistant message so its persisted metadata can be inspected."""

    def _prepare_compaction(self, state, *, force=False):
        self.prepare_calls += 1
        return (state["messages"][:-1], state["messages"][-1:], state.get("summary_text"), 10)


@pytest.mark.asyncio
async def test_compact_thread_context_reads_materialized_state_and_overwrites_messages(monkeypatch):
    messages = [
        HumanMessage(content="old question"),
        AIMessage(content="old answer"),
        HumanMessage(content="latest question"),
    ]
    accessor = _FakeAccessor(
        {
            "messages": messages,
            "summary_text": "OLD SUMMARY",
            "sandbox": object(),
        }
    )
    middleware = _FakeCompactionMiddleware()
    monkeypatch.setattr(
        context_compaction,
        "_create_compaction_middleware",
        lambda **_kwargs: middleware,
    )
    import deerflow.config.agents_config as agents_config

    monkeypatch.setattr(agents_config, "load_agent_config", lambda name, **_kw: None)

    result = await compact_thread_context(
        accessor,
        "thread-1",
        app_config=SimpleNamespace(),
        user_id="user-1",
        agent_name="research-agent",
    )

    assert result.compacted is True
    assert result.removed_message_count == 2
    assert result.preserved_message_count == 1
    assert result.summary_updated is True
    assert result.checkpoint_id == "ckpt-compacted"
    assert result.total_tokens == 123

    assert accessor.update_args is not None
    update_config, written_values, as_node = accessor.update_args
    assert update_config == accessor.snapshot.config
    assert isinstance(written_values["messages"], Overwrite)
    assert written_values["messages"].value == [messages[-1]]
    assert written_values["summary_text"] == "COMPRESSED SUMMARY"
    assert as_node == "manual_compaction"
    assert middleware.prepare_calls == 1
    assert middleware.runtime_contexts == [
        {"thread_id": "thread-1", "user_id": "user-1", "agent_name": "research-agent"},
    ]


@pytest.mark.asyncio
async def test_compact_thread_context_clears_the_stale_context_usage_stamp(monkeypatch):
    from deerflow.agents.middlewares.context_usage_middleware import CONTEXT_USAGE_KEY

    stamped = AIMessage(
        content="old answer",
        additional_kwargs={
            CONTEXT_USAGE_KEY: {"conversation_tokens": 40, "context_window": 1000},
            "display": "kept",
        },
    )
    accessor = _FakeAccessor({"messages": [HumanMessage(content="old question"), stamped]})
    monkeypatch.setattr(
        context_compaction,
        "_create_compaction_middleware",
        lambda **_kwargs: _PreserveAIMiddleware(),
    )

    await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    assert accessor.update_args is not None
    preserved = accessor.update_args[1]["messages"].value
    assert [message.additional_kwargs for message in preserved] == [{"display": "kept"}]
    # The retained message is copied, not mutated in place.
    assert CONTEXT_USAGE_KEY in stamped.additional_kwargs


@pytest.mark.asyncio
async def test_compact_thread_context_rejects_genuine_interrupt_pause(monkeypatch):
    accessor = _FakeAccessor({"messages": [HumanMessage(content="question"), AIMessage(content="answer")]})
    accessor.snapshot.next = ("agent",)
    accessor.snapshot.tasks = (SimpleNamespace(interrupts=(SimpleNamespace(value={"kind": "hitl_approval"}),)),)
    create_middleware = MagicMock(return_value=_FakeCompactionMiddleware())
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", create_middleware)

    with pytest.raises(ContextCompactionPendingWork, match="resumable pending execution"):
        await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    create_middleware.assert_not_called()
    assert accessor.update_args is None


@pytest.mark.asyncio
async def test_compact_thread_context_allows_terminal_mid_graph_snapshot(monkeypatch):
    messages = [HumanMessage(content="old question"), AIMessage(content="old answer"), HumanMessage(content="latest question")]
    accessor = _FakeAccessor({"messages": messages})
    # Errored/cancelled graphs can retain next nodes without resumable tasks.
    accessor.snapshot.next = ("tools",)
    middleware = _FakeCompactionMiddleware()
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", lambda **_kwargs: middleware)

    result = await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    assert result.compacted is True
    assert accessor.update_args is not None


@pytest.mark.asyncio
async def test_compact_thread_context_rejects_unavailable_checkpoint_before_summarizing(monkeypatch):
    accessor = _FakeAccessor({"messages": [HumanMessage(content="question"), AIMessage(content="answer")]})
    accessor.aget_tuple = AsyncMock(return_value=None)
    accessor.aupdate = AsyncMock(wraps=accessor.aupdate)
    middleware = _FakeCompactionMiddleware()
    create_middleware = MagicMock(return_value=middleware)
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", create_middleware)

    with pytest.raises(ContextCompactionPendingWork, match="checkpoint is unavailable.*Cannot verify pending execution"):
        await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    accessor.aget_tuple.assert_awaited_once()
    create_middleware.assert_not_called()
    assert middleware.prepare_calls == 0
    assert middleware.runtime_contexts == []
    accessor.aupdate.assert_not_awaited()


@pytest.mark.asyncio
async def test_compact_thread_context_falls_back_to_sync_head_and_history(monkeypatch):
    messages = [HumanMessage(content="question"), AIMessage(content="answer")]
    head = SimpleNamespace(checkpoint={"channel_values": {"messages": messages}}, pending_writes=())
    paused = SimpleNamespace(
        checkpoint={"channel_values": {"messages": messages}},
        pending_writes=(("task-1", "__interrupt__", SimpleNamespace(value={"kind": "hitl_approval"})),),
    )

    class SyncOnlySaver:
        list_called = False

        async def alist(self, *args, **kwargs):
            raise NotImplementedError
            yield  # pragma: no cover

        def list(self, *args, **kwargs):
            self.list_called = True
            return iter((head, paused))

        def get_tuple(self, *args, **kwargs):
            return head

    saver = SyncOnlySaver()
    accessor = _FakeAccessor({"messages": messages})
    accessor.checkpointer = saver
    accessor.aget_tuple = AsyncMock(side_effect=NotImplementedError)
    accessor.get_tuple = saver.get_tuple
    create_middleware = MagicMock(return_value=_FakeCompactionMiddleware())
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", create_middleware)

    with pytest.raises(ContextCompactionPendingWork, match="resumable pending execution"):
        await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    accessor.aget_tuple.assert_awaited_once()
    assert saver.list_called
    create_middleware.assert_not_called()
    assert accessor.update_args is None


@pytest.mark.asyncio
async def test_compact_thread_context_falls_back_to_sync_current_tuple_without_history(monkeypatch):
    messages = [HumanMessage(content="question"), AIMessage(content="answer")]
    paused = SimpleNamespace(
        checkpoint={"channel_values": {"messages": messages}},
        pending_writes=(("task-1", "__interrupt__", SimpleNamespace(value={"kind": "hitl_approval"})),),
    )

    class TupleOnlySaver:
        def __init__(self):
            self.calls = []

        async def alist(self, *args, **kwargs):
            self.calls.append("alist")
            raise NotImplementedError
            yield  # pragma: no cover

        def list(self, *args, **kwargs):
            self.calls.append("list")
            raise NotImplementedError

        async def aget_tuple(self, *args, **kwargs):
            self.calls.append("aget_tuple")
            raise NotImplementedError

        def get_tuple(self, *args, **kwargs):
            self.calls.append("get_tuple")
            return paused

    saver = TupleOnlySaver()
    accessor = _FakeAccessor({"messages": messages})
    accessor.checkpointer = saver
    accessor.aget_tuple = AsyncMock(side_effect=NotImplementedError)
    accessor.get_tuple = saver.get_tuple
    create_middleware = MagicMock(return_value=_FakeCompactionMiddleware())
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", create_middleware)

    with pytest.raises(ContextCompactionPendingWork, match="resumable pending execution"):
        await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    assert saver.calls == ["get_tuple", "alist", "list", "aget_tuple", "get_tuple"]
    create_middleware.assert_not_called()
    assert accessor.update_args is None


@pytest.mark.asyncio
async def test_compact_thread_context_real_mutation_graph_finishes_without_scheduling(monkeypatch):
    messages = [
        HumanMessage(id="h1", content="old question"),
        AIMessage(id="a1", content="old answer"),
        HumanMessage(id="h2", content="latest question"),
    ]
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                checkpointer=InMemorySaver(),
                checkpoint_channel_mode="delta",
                store=None,
            )
        )
    )
    seed_accessor, seed_config = gateway_services.build_checkpoint_state_mutation_accessor(
        request,
        thread_id="thread-real-compaction",
        as_node="seed",
    )
    seed_config["metadata"] = {
        CHECKPOINT_AGENT_NAME_METADATA_KEY: DEFAULT_AGENT_NAME_METADATA_VALUE,
    }
    await seed_accessor.aupdate(
        seed_config,
        {
            "messages": Overwrite(messages),
            "summary_text": "OLD SUMMARY",
        },
        as_node="seed",
    )
    accessor, config = gateway_services.build_checkpoint_state_mutation_accessor(
        request,
        thread_id="thread-real-compaction",
        as_node="manual_compaction",
    )
    monkeypatch.setattr(
        context_compaction,
        "_create_compaction_middleware",
        lambda **_kwargs: _FakeCompactionMiddleware(),
    )

    result = await compact_thread_context(
        accessor,
        "thread-real-compaction",
        app_config=SimpleNamespace(),
    )
    snapshot = await accessor.aget(config)

    assert result.compacted is True
    assert [message.id for message in snapshot.values["messages"]] == ["h2"]
    assert snapshot.values["summary_text"] == "COMPRESSED SUMMARY"
    assert snapshot.next == ()
    assert snapshot.metadata[CHECKPOINT_AGENT_NAME_METADATA_KEY] == DEFAULT_AGENT_NAME_METADATA_VALUE


@pytest.mark.asyncio
async def test_compact_thread_context_preserves_middleware_contributed_channels(monkeypatch):
    """Compaction must not drop channels the base ThreadState does not know.

    Contract lock for fork inheritance: the compaction write carries only
    messages + summary_text (base channels), so a middleware-contributed
    channel survives even though the mutation graph compiles with the base
    schema. If LangGraph ever stops cloning unknown channels into forked
    checkpoints, this test fails before production state is lost.
    """
    from deerflow.runtime.checkpoint_state import build_state_mutation_graph

    class ExtensionState(TypedDict):
        messages: Annotated[list, add_messages]
        memory_notes: NotRequired[str]

    messages = [
        HumanMessage(id="h1", content="old question"),
        AIMessage(id="a1", content="old answer"),
        HumanMessage(id="h2", content="latest question"),
    ]
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                checkpointer=InMemorySaver(),
                checkpoint_channel_mode="full",
                store=None,
            )
        )
    )
    seed_graph = build_state_mutation_graph("seed", "full", ExtensionState)
    seed_accessor = CheckpointStateAccessor.bind(seed_graph, request.app.state.checkpointer, mode="full")
    seed_config = {"configurable": {"thread_id": "thread-ext-compaction", "checkpoint_ns": ""}}
    await seed_accessor.aupdate(
        seed_config,
        {"messages": messages, "memory_notes": "extension-value"},
        as_node="seed",
    )

    # Production path: compact uses the base-schema mutation accessor.
    accessor, config = gateway_services.build_checkpoint_state_mutation_accessor(
        request,
        thread_id="thread-ext-compaction",
        as_node="manual_compaction",
    )
    monkeypatch.setattr(
        context_compaction,
        "_create_compaction_middleware",
        lambda **_kwargs: _FakeCompactionMiddleware(),
    )

    result = await compact_thread_context(
        accessor,
        "thread-ext-compaction",
        app_config=SimpleNamespace(),
    )
    snapshot = await seed_accessor.aget(config)

    assert result.compacted is True
    assert [message.id for message in snapshot.values["messages"]] == ["h2"]
    assert snapshot.values["memory_notes"] == "extension-value"


@pytest.mark.asyncio
async def test_compact_thread_context_returns_noop_without_writing(monkeypatch):
    accessor = _FakeAccessor(
        {
            "messages": [HumanMessage(content="latest only")],
        }
    )
    middleware = _FakeCompactionMiddleware(should_compact=False)
    monkeypatch.setattr(
        context_compaction,
        "_create_compaction_middleware",
        lambda **_kwargs: middleware,
    )

    result = await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    assert result.compacted is False
    assert result.reason == "not_enough_messages"
    assert accessor.update_args is None
    assert middleware.prepare_calls == 1


@pytest.mark.asyncio
async def test_compact_thread_context_raises_on_summary_generation_failure(monkeypatch):
    """A compressible thread whose summary LLM fails (after the run-model fallback) is
    a real failure: it must surface via the already-consumed ``ContextCompactionFailed``
    path (HTTP 500 -> frontend error toast), not a ``compacted=False`` result that the
    frontend renders as the benign "does not need compaction" toast."""
    accessor = _FakeAccessor(
        {
            "messages": [
                HumanMessage(content="old question"),
                AIMessage(content="old answer"),
                HumanMessage(content="latest question"),
            ],
        }
    )

    captured: dict[str, object] = {}

    class _FailingMiddleware:
        async def acompact_state(self, state, runtime, *, force=False, raise_on_failure=False):
            # The manual path must opt into raise_on_failure regardless of force.
            captured["raise_on_failure"] = raise_on_failure
            raise SummaryGenerationError("summary generation failed")

    monkeypatch.setattr(
        context_compaction,
        "_create_compaction_middleware",
        lambda **_kwargs: _FailingMiddleware(),
    )

    with pytest.raises(ContextCompactionFailed):
        await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    assert captured["raise_on_failure"] is True
    assert accessor.update_args is None


def _model_app_config(*names):
    models = [SimpleNamespace(name=n) for n in names]
    return SimpleNamespace(
        models=models,
        get_model_config=lambda n: next((m for m in models if m.name == n), None),
    )


@pytest.mark.asyncio
async def test_resolve_request_model_overrides_agent_and_default(monkeypatch):
    """The selected request model wins over both the custom-agent model and the default,
    mirroring lead resolution (request -> agent -> default). A supplied request model
    also short-circuits the agent-config filesystem read entirely."""
    import deerflow.config.agents_config as agents_config

    def _fail(name, **_kw):
        raise AssertionError("agent config must not be loaded when a request model is supplied")

    monkeypatch.setattr(agents_config, "load_agent_config", _fail)
    app_config = _model_app_config("default-model", "agent-model", "selected-model")

    got = await context_compaction._aresolve_thread_model_name("selected-model", "research-agent", "user-1", app_config)
    assert got == "selected-model"


@pytest.mark.asyncio
async def test_resolve_invalid_request_model_falls_to_default_not_agent(monkeypatch):
    """A request model that is not a configured model falls straight to the default —
    the agent model is only consulted when no request model was supplied, matching
    ``lead_agent._resolve_model_name(requested or agent)``."""
    import deerflow.config.agents_config as agents_config

    monkeypatch.setattr(agents_config, "load_agent_config", lambda name, **_kw: SimpleNamespace(model="agent-model"))
    app_config = _model_app_config("default-model", "agent-model")

    got = await context_compaction._aresolve_thread_model_name("ghost-model", "research-agent", "user-1", app_config)
    assert got == "default-model"


@pytest.mark.asyncio
async def test_resolve_agent_model_when_no_request_model(monkeypatch):
    """With no request model, a custom-agent thread summarizes with its own model, and
    the agent config is loaded with the owning ``user_id`` (per-user agent directory)."""
    import deerflow.config.agents_config as agents_config

    seen: dict[str, object] = {}

    def _load(name, *, user_id=None):
        seen["name"] = name
        seen["user_id"] = user_id
        return SimpleNamespace(model="agent-model")

    monkeypatch.setattr(agents_config, "load_agent_config", _load)
    app_config = _model_app_config("default-model", "agent-model")

    got = await context_compaction._aresolve_thread_model_name(None, "research-agent", "user-1", app_config)
    assert got == "agent-model"
    assert seen == {"name": "research-agent", "user_id": "user-1"}


@pytest.mark.asyncio
async def test_resolve_falls_back_to_default(monkeypatch):
    """No agent, an unloadable agent config, or an agent whose model is not configured all
    resolve to the default model rather than failing compaction."""
    import deerflow.config.agents_config as agents_config

    app_config = _model_app_config("default-model")

    # No request model and no agent → default.
    assert await context_compaction._aresolve_thread_model_name(None, None, "user-1", app_config) == "default-model"

    # Agent config cannot be loaded (missing/unparseable) → default, not a crash.
    def _raise(name, **_kw):
        raise FileNotFoundError("agent directory not found")

    monkeypatch.setattr(agents_config, "load_agent_config", _raise)
    assert await context_compaction._aresolve_thread_model_name(None, "ghost-agent", "user-1", app_config) == "default-model"

    # Agent's model is not a configured model → default.
    monkeypatch.setattr(agents_config, "load_agent_config", lambda name, **_kw: SimpleNamespace(model="unconfigured"))
    assert await context_compaction._aresolve_thread_model_name(None, "x-agent", "user-1", app_config) == "default-model"


@pytest.mark.asyncio
async def test_resolve_agent_config_load_runs_off_the_event_loop(monkeypatch):
    """The blocking agent-config read must run off the event loop (``asyncio.to_thread``),
    not synchronously before the first await where the strict blocking-IO gate would flag
    it and the broad except would then mask the ``BlockingError`` as a default fallback."""
    import threading

    import deerflow.config.agents_config as agents_config

    main_thread = threading.get_ident()
    seen: dict[str, object] = {}

    def _load(name, *, user_id=None):
        seen["thread"] = threading.get_ident()
        return SimpleNamespace(model="agent-model")

    monkeypatch.setattr(agents_config, "load_agent_config", _load)
    app_config = _model_app_config("default-model", "agent-model")

    got = await context_compaction._aresolve_thread_model_name(None, "research-agent", "user-1", app_config)
    assert got == "agent-model"
    assert seen["thread"] != main_thread


@pytest.mark.asyncio
async def test_compact_thread_context_threads_selected_model_to_factory(monkeypatch):
    """Route/client path: the model selected for the thread request reaches the
    summarization factory as ``run_model_name`` — covering the real call, not only the
    resolver in isolation (request override -> agent -> default)."""
    import deerflow.config.agents_config as agents_config

    monkeypatch.setattr(agents_config, "load_agent_config", lambda name, **_kw: SimpleNamespace(model="agent-model"))
    app_config = _model_app_config("default-model", "agent-model", "selected-model")

    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured["run_model_name"] = kwargs.get("run_model_name")
        return _FakeCompactionMiddleware()

    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", _capture)

    messages = [HumanMessage(content="old"), AIMessage(content="a"), HumanMessage(content="new")]

    # 1. Explicit request model wins.
    await compact_thread_context(_FakeAccessor({"messages": messages}), "thread-1", app_config=app_config, user_id="user-1", agent_name="research-agent", model_name="selected-model")
    assert captured["run_model_name"] == "selected-model"

    # 2. No request model → the custom agent's model.
    await compact_thread_context(_FakeAccessor({"messages": messages}), "thread-1", app_config=app_config, user_id="user-1", agent_name="research-agent")
    assert captured["run_model_name"] == "agent-model"

    # 3. No request model, no agent → default.
    await compact_thread_context(_FakeAccessor({"messages": messages}), "thread-1", app_config=app_config, user_id="user-1")
    assert captured["run_model_name"] == "default-model"


@pytest.mark.asyncio
async def test_manual_compaction_skips_memory_flush_for_opted_out_agent(monkeypatch):
    """The /compact path must honor the Custom Agent's complete memory opt-out."""
    import deerflow.config.agents_config as agents_config

    config_reads: list[tuple[str, str | None]] = []

    def _load_agent_config(name, *, user_id=None):
        config_reads.append((name, user_id))
        return SimpleNamespace(model="agent-model", memory_enabled=False)

    monkeypatch.setattr(
        agents_config,
        "load_agent_config",
        _load_agent_config,
    )
    app_config = _model_app_config("default-model", "agent-model", "requested-model")
    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _FakeCompactionMiddleware()

    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", _capture)
    messages = [HumanMessage(content="old"), AIMessage(content="answer"), HumanMessage(content="new")]

    result = await compact_thread_context(
        _FakeAccessor(
            {"messages": messages},
            metadata={CHECKPOINT_AGENT_NAME_METADATA_KEY: "stateless-worker"},
        ),
        "thread-1",
        app_config=app_config,
        user_id="user-1",
        agent_name="stateless-worker",
        model_name="requested-model",
    )

    assert result.compacted is True
    assert captured["run_model_name"] == "requested-model"
    assert captured["skip_memory_flush"] is True
    assert config_reads == [("stateless-worker", "user-1")]


@pytest.mark.asyncio
async def test_manual_compaction_fails_closed_when_agent_policy_cannot_load(monkeypatch):
    """An unreadable Custom Agent config must not authorize a durable write."""
    import deerflow.config.agents_config as agents_config

    def _raise(*_args, **_kwargs):
        raise OSError("agent config unavailable")

    monkeypatch.setattr(agents_config, "load_agent_config", _raise)
    app_config = _model_app_config("default-model", "requested-model")
    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _FakeCompactionMiddleware()

    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", _capture)
    messages = [HumanMessage(content="old"), AIMessage(content="answer"), HumanMessage(content="new")]

    result = await compact_thread_context(
        _FakeAccessor(
            {"messages": messages},
            metadata={CHECKPOINT_AGENT_NAME_METADATA_KEY: "stateless-worker"},
        ),
        "thread-1",
        app_config=app_config,
        user_id="user-1",
        agent_name="stateless-worker",
        model_name="requested-model",
    )

    assert result.compacted is True
    assert captured["run_model_name"] == "requested-model"
    assert captured["skip_memory_flush"] is True


@pytest.mark.parametrize(
    "request_agent_name",
    [None, "memory-enabled-impostor"],
    ids=["omitted-agent", "forged-agent"],
)
@pytest.mark.asyncio
async def test_manual_compaction_uses_checkpoint_agent_for_memory_policy(monkeypatch, request_agent_name):
    """The state-producing run, not the request body, owns memory policy."""
    import deerflow.config.agents_config as agents_config

    config_reads: list[str] = []

    def _load_agent_config(name, **_kwargs):
        config_reads.append(name)
        if name != "stateless-worker":
            raise AssertionError(f"untrusted agent name reached policy lookup: {name}")
        return SimpleNamespace(model="agent-model", memory_enabled=False)

    monkeypatch.setattr(agents_config, "load_agent_config", _load_agent_config)
    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _FakeCompactionMiddleware()

    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", _capture)
    messages = [HumanMessage(content="old"), AIMessage(content="answer"), HumanMessage(content="new")]
    accessor = _FakeAccessor(
        {"messages": messages},
        metadata={CHECKPOINT_AGENT_NAME_METADATA_KEY: "stateless-worker"},
    )

    result = await compact_thread_context(
        accessor,
        "thread-1",
        app_config=_model_app_config("default-model", "agent-model"),
        user_id="user-1",
        agent_name=request_agent_name,
    )

    assert result.compacted is True
    assert captured["skip_memory_flush"] is True
    assert config_reads == ["stateless-worker"]
    assert accessor.update_args[0]["metadata"][CHECKPOINT_AGENT_NAME_METADATA_KEY] == "stateless-worker"


@pytest.mark.asyncio
async def test_manual_compaction_uses_checkpoint_agent_for_flush_bucket(monkeypatch):
    """A trusted policy and its memory bucket must come from the same binding."""
    import deerflow.config.agents_config as agents_config

    config_reads: list[str] = []

    def _load_agent_config(name, **_kwargs):
        config_reads.append(name)
        return SimpleNamespace(model=None, memory_enabled=True)

    monkeypatch.setattr(agents_config, "load_agent_config", _load_agent_config)
    middleware = _FakeCompactionMiddleware()
    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return middleware

    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", _capture)
    messages = [HumanMessage(content="old"), AIMessage(content="answer"), HumanMessage(content="new")]

    await compact_thread_context(
        _FakeAccessor(
            {"messages": messages},
            metadata={CHECKPOINT_AGENT_NAME_METADATA_KEY: "real-agent"},
        ),
        "thread-1",
        app_config=_model_app_config("default-model"),
        user_id="user-1",
        agent_name="memory-enabled-impostor",
    )

    assert captured["skip_memory_flush"] is False
    assert config_reads == ["real-agent"]
    assert middleware.runtime_contexts == [
        {"thread_id": "thread-1", "user_id": "user-1", "agent_name": "real-agent"},
    ]


@pytest.mark.parametrize(
    ("checkpoint_metadata", "request_agent_name", "expected_skip"),
    [
        ({}, "memory-enabled-impostor", True),
        ({CHECKPOINT_AGENT_NAME_METADATA_KEY: None}, "memory-enabled-impostor", True),
        ({CHECKPOINT_AGENT_NAME_METADATA_KEY: "../invalid"}, "memory-enabled-impostor", True),
        ({CHECKPOINT_AGENT_NAME_METADATA_KEY: DEFAULT_AGENT_NAME_METADATA_VALUE}, "memory-enabled-impostor", False),
    ],
    ids=["legacy-missing", "non-string-binding", "invalid-binding", "bound-default-agent"],
)
@pytest.mark.asyncio
async def test_manual_compaction_fails_closed_without_valid_checkpoint_agent_binding(
    monkeypatch,
    caplog,
    checkpoint_metadata,
    request_agent_name,
    expected_skip,
):
    """Only an explicit valid checkpoint binding may authorize memory flush."""
    import deerflow.config.agents_config as agents_config

    monkeypatch.setattr(
        agents_config,
        "load_agent_config",
        lambda name, **_kwargs: SimpleNamespace(model=None, memory_enabled=True),
    )
    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _FakeCompactionMiddleware()

    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", _capture)
    messages = [HumanMessage(content="old"), AIMessage(content="answer"), HumanMessage(content="new")]

    await compact_thread_context(
        _FakeAccessor({"messages": messages}, metadata=checkpoint_metadata),
        "thread-1",
        app_config=_model_app_config("default-model"),
        user_id="user-1",
        agent_name=request_agent_name,
    )

    assert captured["skip_memory_flush"] is expected_skip
    if checkpoint_metadata == {}:
        assert "checkpoint carries no agent binding" in caplog.text


@pytest.mark.parametrize(
    "scenario",
    [
        "off_head_parallel_partial",
        "head_only_sequential_interrupt",
        "cross_checkpoint_partial_resume",
        "prior_error_before_fresh_interrupt",
        "error_before_consuming_resume",
        "errored_resume",
        "unresolved_interrupt_on_input_checkpoint",
        "off_head_interrupt_hidden_by_metadata_only_update",
        "copied_paused_checkpoint_branch_trigger",
        "copied_paused_checkpoint_join_trigger",
        "copied_paused_checkpoint_join_with_plus_node_name",
        "copied_paused_checkpoint_deferred_join_trigger",
        "static_breakpoint_branch_trigger_without_error",
        "exhausted_history_window_parent_lookup",
    ],
)
@pytest.mark.asyncio
async def test_compact_thread_context_rejects_unresolved_interrupt_with_resume_writes(monkeypatch, scenario):
    """Control writes (``__resume__``, ``__error__``) must not settle an interrupt without a non-control output write."""
    messages = [HumanMessage(content="question"), AIMessage(content="answer")]
    qa = SimpleNamespace(value={"branch": "a"})
    qb = SimpleNamespace(value={"branch": "b"})
    q2 = SimpleNamespace(value={"step": 2})

    accessor = _FakeAccessor({"messages": messages})
    if scenario == "head_only_sequential_interrupt":
        head = SimpleNamespace(
            checkpoint={"channel_values": {"messages": messages}},
            pending_writes=(
                (NULL_TASK_ID, "__resume__", "one"),
                ("task-1", "__resume__", ["one"]),
                ("task-1", "__interrupt__", q2),
            ),
        )
        accessor.checkpointer = None
        accessor.aget_tuple = AsyncMock(return_value=head)
    else:
        if scenario == "off_head_parallel_partial":
            tuples = (
                SimpleNamespace(checkpoint={"channel_values": {"messages": messages}}, pending_writes=()),
                SimpleNamespace(
                    checkpoint={"channel_values": {"messages": messages}},
                    pending_writes=(
                        ("task-1", "__resume__", ["a"]),
                        ("task-1", "__interrupt__", qa),
                        ("task-1", "messages", []),
                        ("task-2", "__interrupt__", qb),
                    ),
                ),
            )
        elif scenario == "prior_error_before_fresh_interrupt":
            tuples = (
                SimpleNamespace(
                    checkpoint={"channel_values": {"messages": messages}},
                    pending_writes=(
                        ("task-1", "__error__", "transient failure"),
                        ("task-1", "__interrupt__", qa),
                    ),
                ),
            )
        elif scenario == "error_before_consuming_resume":
            tuples = (
                SimpleNamespace(
                    checkpoint={"channel_values": {"messages": messages}},
                    pending_writes=(
                        (NULL_TASK_ID, "__resume__", "yes"),
                        ("task-1", "__error__", "boom"),
                        ("task-1", "__interrupt__", qa),
                    ),
                ),
            )
        elif scenario == "errored_resume":
            tuples = (
                SimpleNamespace(
                    checkpoint={"channel_values": {"messages": messages}},
                    pending_writes=(
                        (NULL_TASK_ID, "__resume__", "yes"),
                        ("task-1", "__resume__", ["yes"]),
                        ("task-1", "__interrupt__", qa),
                        ("task-1", "__error__", "boom"),
                    ),
                ),
            )
        elif scenario == "unresolved_interrupt_on_input_checkpoint":
            tuples = (
                SimpleNamespace(
                    checkpoint={"channel_values": {"messages": messages}},
                    metadata={"source": "input", "step": 1},
                    pending_writes=(("task-1", "__interrupt__", qa),),
                ),
            )
        elif scenario == "off_head_interrupt_hidden_by_metadata_only_update":
            tuples = (
                SimpleNamespace(
                    checkpoint={"channel_values": {"messages": messages}},
                    metadata={"source": "update", "step": 1},
                    pending_writes=(),
                ),
                SimpleNamespace(
                    checkpoint={"channel_values": {"messages": messages}},
                    metadata={"source": "loop", "step": 0},
                    pending_writes=(("task-1", "__interrupt__", qa),),
                ),
            )
        elif scenario == "copied_paused_checkpoint_branch_trigger":
            tuples = (
                SimpleNamespace(
                    config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-fork"}},
                    parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                    checkpoint={
                        "channel_values": {"messages": messages, "branch:to:pause": None},
                        "channel_versions": {"branch:to:pause": "2"},
                        "versions_seen": {"__start__": {"__start__": "1"}},
                    },
                    metadata={"source": "fork", "step": 1},
                    pending_writes=(),
                ),
                SimpleNamespace(
                    config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-paused"}},
                    parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                    checkpoint={"channel_values": {"messages": messages}},
                    metadata={"source": "loop", "step": 0},
                    pending_writes=(("task-1", "__interrupt__", qa),),
                ),
            )
        elif scenario == "copied_paused_checkpoint_join_trigger":
            tuples = (
                SimpleNamespace(
                    config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-fork"}},
                    parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                    checkpoint={
                        "channel_values": {"messages": messages, "join:a+b:c": {"a", "b"}},
                        "channel_versions": {"join:a+b:c": "3"},
                        "versions_seen": {},
                    },
                    metadata={"source": "fork", "step": 2},
                    pending_writes=(),
                ),
            )
        elif scenario == "copied_paused_checkpoint_join_with_plus_node_name":
            tuples = (
                SimpleNamespace(
                    config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-fork"}},
                    parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                    checkpoint={
                        "channel_values": {"messages": messages, "join:fetch+parse+rank:joiner": {"fetch+parse", "rank"}},
                        "channel_versions": {"join:fetch+parse+rank:joiner": "3"},
                        "versions_seen": {},
                    },
                    metadata={"source": "fork", "step": 2},
                    pending_writes=(),
                ),
            )
        elif scenario == "copied_paused_checkpoint_deferred_join_trigger":
            tuples = (
                SimpleNamespace(
                    config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-fork"}},
                    parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                    checkpoint={
                        "channel_values": {"messages": messages, "join:a+b:joiner": [{"a", "b"}, True]},
                        "channel_versions": {"join:a+b:joiner": "3"},
                        "versions_seen": {},
                    },
                    metadata={"source": "fork", "step": 2},
                    pending_writes=(),
                ),
            )
        elif scenario == "static_breakpoint_branch_trigger_without_error":
            tuples = (
                SimpleNamespace(
                    config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-break"}},
                    parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                    checkpoint={
                        "channel_values": {"messages": messages, "branch:to:step2": None},
                        "channel_versions": {"branch:to:step2": "2"},
                        "versions_seen": {"step1": {"branch:to:step1": "1"}},
                    },
                    metadata={"source": "loop", "step": 1},
                    pending_writes=(),
                ),
            )
        elif scenario == "exhausted_history_window_parent_lookup":
            tuples = tuple(
                SimpleNamespace(
                    config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": f"ckpt-u-{i}"}},
                    parent_config={
                        "configurable": {
                            "thread_id": "thread-1",
                            "checkpoint_ns": "",
                            "checkpoint_id": f"ckpt-u-{i + 1}" if i < 19 else "ckpt-0",
                        }
                    },
                    checkpoint={"channel_values": {"messages": messages}},
                    metadata={"source": "update", "step": 20 - i},
                    pending_writes=(),
                )
                for i in range(20)
            )
            older_parent = SimpleNamespace(
                config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-0"}},
                parent_config=None,
                checkpoint={"channel_values": {"messages": messages}},
                metadata={"source": "loop", "step": 0},
                pending_writes=(("task-1", "__interrupt__", qa),),
            )
        else:
            tuples = (
                SimpleNamespace(checkpoint={"channel_values": {"messages": messages}}, pending_writes=(("task-1", "__resume__", "a"),)),
                SimpleNamespace(
                    checkpoint={"channel_values": {"messages": messages}},
                    pending_writes=(
                        ("task-1", "__interrupt__", qa),
                        ("task-2", "__interrupt__", qb),
                    ),
                ),
            )

        lookup_by_id = {cfg_id: item for item in tuples if (cfg_id := (getattr(item, "config", None) or {}).get("configurable", {}).get("checkpoint_id"))}
        if scenario == "exhausted_history_window_parent_lookup":
            lookup_by_id["ckpt-0"] = older_parent

        class _HistorySaver:
            async def alist(self, *args, **kwargs):
                for item in tuples:
                    yield item

            async def aget_tuple(self, config):
                ckpt_id = (config or {}).get("configurable", {}).get("checkpoint_id")
                return lookup_by_id.get(ckpt_id)

        accessor.checkpointer = _HistorySaver()
        if scenario in {
            "copied_paused_checkpoint_branch_trigger",
            "copied_paused_checkpoint_join_trigger",
            "copied_paused_checkpoint_join_with_plus_node_name",
            "copied_paused_checkpoint_deferred_join_trigger",
            "static_breakpoint_branch_trigger_without_error",
            "exhausted_history_window_parent_lookup",
        }:
            accessor.aget_tuple = AsyncMock(return_value=tuples[0])

    create_middleware = MagicMock(return_value=_FakeCompactionMiddleware())
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", create_middleware)

    with pytest.raises(ContextCompactionPendingWork, match="resumable pending execution"):
        await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    create_middleware.assert_not_called()
    assert accessor.update_args is None


@pytest.mark.parametrize(
    "scenario",
    [
        "no_writes_completion",
        "superseded_by_fresh_input",
        "legacy_no_writes_committed_loop_successor",
        "copied_completed_checkpoint_skips_paused_sibling",
        "copied_completed_checkpoint_with_empty_join_barrier",
        "terminal_error_with_unseen_branch_trigger",
        "terminal_error_under_metadata_update_with_unseen_branch_trigger",
        "completed_deferred_join_barrier",
        "partial_join_with_plus_node_name",
    ],
)
@pytest.mark.asyncio
async def test_compact_thread_context_allows_settled_interrupt_writes(monkeypatch, scenario):
    """Tasks settled by ``__no_writes__``, a committed ``source="loop"`` step, a fresh ``source="input"`` turn, or an idle ``source="fork"`` copy are not pending interrupts."""
    messages = [HumanMessage(content="question"), AIMessage(content="answer")]
    q1 = SimpleNamespace(value={"question": "continue?"})
    if scenario == "no_writes_completion":
        tuples = (
            SimpleNamespace(checkpoint={"channel_values": {"messages": messages}}, pending_writes=()),
            SimpleNamespace(
                checkpoint={"channel_values": {"messages": messages}},
                pending_writes=(
                    (NULL_TASK_ID, "__resume__", "yes"),
                    ("task-1", "__resume__", ["yes"]),
                    ("task-1", "__interrupt__", q1),
                    ("task-1", "__no_writes__", None),
                ),
            ),
        )
    elif scenario == "legacy_no_writes_committed_loop_successor":
        tuples = (
            SimpleNamespace(
                checkpoint={"channel_values": {"messages": messages}},
                metadata={"source": "loop", "step": 1},
                pending_writes=(),
            ),
            SimpleNamespace(
                checkpoint={"channel_values": {"messages": messages}},
                metadata={"source": "loop", "step": 0},
                pending_writes=(
                    (NULL_TASK_ID, "__resume__", "yes"),
                    ("task-1", "__resume__", ["yes"]),
                    ("task-1", "__interrupt__", q1),
                ),
            ),
        )
    elif scenario == "copied_completed_checkpoint_skips_paused_sibling":
        tuples = (
            SimpleNamespace(
                config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-fork"}},
                parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                checkpoint={"channel_values": {"messages": messages}},
                metadata={"source": "fork", "step": 3},
                pending_writes=(),
            ),
            SimpleNamespace(
                config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-paused"}},
                parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                checkpoint={"channel_values": {"messages": messages}},
                metadata={"source": "loop", "step": 2},
                pending_writes=(("task-1", "__interrupt__", q1),),
            ),
        )
    elif scenario == "copied_completed_checkpoint_with_empty_join_barrier":
        tuples = (
            SimpleNamespace(
                config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-fork"}},
                parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                checkpoint={"channel_values": {"messages": messages, "join:a+b:c": set()}},
                metadata={"source": "fork", "step": 3},
                pending_writes=(),
            ),
        )
    elif scenario == "terminal_error_with_unseen_branch_trigger":
        tuples = (
            SimpleNamespace(
                config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-err"}},
                parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                checkpoint={
                    "channel_values": {"messages": messages, "branch:to:model": None},
                    "channel_versions": {"branch:to:model": "5"},
                    "versions_seen": {"model": {"branch:to:model": "2"}},
                },
                metadata={"source": "loop", "step": 3},
                pending_writes=(("task-1", "__error__", "RuntimeError('boom')"),),
            ),
        )
    elif scenario == "terminal_error_under_metadata_update_with_unseen_branch_trigger":
        tuples = (
            SimpleNamespace(
                config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-meta"}},
                parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-err"}},
                checkpoint={
                    "channel_values": {"messages": messages, "branch:to:model": None},
                    "channel_versions": {"branch:to:model": "5"},
                    "versions_seen": {"model": {"branch:to:model": "2"}},
                },
                metadata={"source": "update", "step": 4},
                pending_writes=(),
            ),
            SimpleNamespace(
                config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-err"}},
                parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
                checkpoint={
                    "channel_values": {"messages": messages, "branch:to:model": None},
                    "channel_versions": {"branch:to:model": "5"},
                    "versions_seen": {"model": {"branch:to:model": "2"}},
                },
                metadata={"source": "loop", "step": 3},
                pending_writes=(("task-1", "__error__", "RuntimeError('boom')"),),
            ),
        )
    elif scenario == "completed_deferred_join_barrier":
        tuples = (
            SimpleNamespace(
                config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-done"}},
                parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-prev"}},
                checkpoint={
                    "channel_values": {"messages": messages, "join:a+b:joiner": [set(), False]},
                    "channel_versions": {"join:a+b:joiner": "4"},
                    "versions_seen": {},
                },
                metadata={"source": "loop", "step": 2},
                pending_writes=(),
            ),
        )
    elif scenario == "partial_join_with_plus_node_name":
        tuples = (
            SimpleNamespace(
                config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-partial"}},
                parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-prev"}},
                checkpoint={
                    "channel_values": {"messages": messages, "join:fetch+parse+rank:joiner": {"fetch+parse"}},
                    "channel_versions": {"join:fetch+parse+rank:joiner": "3"},
                    "versions_seen": {},
                },
                metadata={"source": "fork", "step": 2},
                pending_writes=(),
            ),
        )
    else:
        tuples = (
            SimpleNamespace(
                checkpoint={"channel_values": {"messages": messages}},
                metadata={"source": "update", "step": 2},
                pending_writes=(),
            ),
            SimpleNamespace(
                checkpoint={"channel_values": {"messages": messages}},
                metadata={"source": "input", "step": 1},
                pending_writes=(("input-task", "messages", []),),
            ),
            SimpleNamespace(
                checkpoint={"channel_values": {"messages": messages}},
                metadata={"source": "loop", "step": 0},
                pending_writes=(
                    (NULL_TASK_ID, "__resume__", "one"),
                    ("task-1", "__resume__", ["one"]),
                    ("task-1", "__interrupt__", q1),
                ),
            ),
        )

    class _HistorySaver:
        async def alist(self, *args, **kwargs):
            for item in tuples:
                yield item

    accessor = _FakeAccessor({"messages": messages})
    accessor.checkpointer = _HistorySaver()
    if scenario in {
        "copied_completed_checkpoint_skips_paused_sibling",
        "copied_completed_checkpoint_with_empty_join_barrier",
        "terminal_error_with_unseen_branch_trigger",
        "terminal_error_under_metadata_update_with_unseen_branch_trigger",
        "completed_deferred_join_barrier",
        "partial_join_with_plus_node_name",
    }:
        accessor.aget_tuple = AsyncMock(return_value=tuples[0])
    middleware = _FakeCompactionMiddleware()
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", lambda **_kwargs: middleware)

    result = await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    assert result.compacted is True
    assert accessor.update_args is not None


@pytest.mark.asyncio
async def test_compact_thread_context_uses_compiled_barrier_channel_for_plus_join(monkeypatch):
    """When ``accessor.graph.channels`` exposes the compiled barrier, readiness uses ``from_checkpoint``."""
    from langgraph.channels import NamedBarrierValue

    messages = [HumanMessage(content="question"), AIMessage(content="answer")]
    head = SimpleNamespace(
        config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-fork"}},
        parent_config={"configurable": {"thread_id": "thread-1", "checkpoint_ns": "", "checkpoint_id": "ckpt-input"}},
        checkpoint={
            "channel_values": {"messages": messages, "join:fetch+parse+rank:joiner": {"fetch+parse", "rank"}},
            "channel_versions": {"join:fetch+parse+rank:joiner": "3"},
            "versions_seen": {},
        },
        metadata={"source": "fork", "step": 2},
        pending_writes=(),
    )

    class _HistorySaver:
        async def alist(self, *args, **kwargs):
            yield head

    accessor = _FakeAccessor({"messages": messages})
    accessor.checkpointer = _HistorySaver()
    accessor.aget_tuple = AsyncMock(return_value=head)
    accessor.graph = SimpleNamespace(channels={"join:fetch+parse+rank:joiner": NamedBarrierValue(str, {"fetch+parse", "rank"})})
    create_middleware = MagicMock(return_value=_FakeCompactionMiddleware())
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", create_middleware)

    with pytest.raises(ContextCompactionPendingWork, match="resumable pending execution"):
        await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    create_middleware.assert_not_called()
    assert accessor.update_args is None

    # A different barrier definition on the compiled channel that does not match
    # the checkpoint value reports unavailable and allows compaction.
    accessor.graph = SimpleNamespace(channels={"join:fetch+parse+rank:joiner": NamedBarrierValue(str, {"fetch", "parse", "rank"})})
    middleware = _FakeCompactionMiddleware()
    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", lambda **_kwargs: middleware)

    result = await compact_thread_context(accessor, "thread-1", app_config=SimpleNamespace())

    assert result.compacted is True
    assert accessor.update_args is not None


@pytest.mark.asyncio
async def test_manual_compaction_routes_memory_flush_to_bound_extension_snapshot(monkeypatch):
    """Manual /compact pre-compaction memory flush must target the run/app snapshot
    instead of falling back to the process-wide memory manager."""
    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    from deerflow.agents.memory import MemoryManager, get_memory_manager, reset_memory_manager
    from deerflow.agents.middlewares import summarization_middleware as sm_module
    from deerflow.config.app_config import AppConfig
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.summarization_config import SummarizationConfig
    from deerflow.extensions import (
        ExtensionRegistry,
        bind_agent_build_extensions,
        reset_loaded_extensions,
        set_loaded_extensions,
    )

    flushes: dict[str, list[str]] = {"A": [], "B": []}

    class _FlushScopedMem(MemoryManager):
        tag: str = "?"

        def __init__(self, *, tag: str, backend_config: dict, mode: str = "middleware") -> None:
            super().__init__(backend_config=backend_config, mode=mode, tag=tag)

        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(tag=str(backend_config.get("tag", "?")), backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            flushes[self.tag].append(f"add:{thread_id}")

        def add_nowait(self, thread_id, messages, *, agent_name=None, user_id=None):
            flushes[self.tag].append(f"flush:{thread_id}")

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            return ""

    class _FakeSummaryModel:
        _llm_type = "fake-chat"
        profile = {"max_input_tokens": 100000}

        def with_config(self, **_kwargs):
            return self

        def invoke(self, _messages, config=None):
            return AIMessage(content="Compact summary")

        async def ainvoke(self, _messages, config=None):
            return AIMessage(content="Compact summary")

    def _build_snapshot(source: str, tag: str):
        def _factory(backend_config, *, mode="middleware", **host_hooks):
            return _FlushScopedMem(tag=tag, backend_config=dict(backend_config), mode=mode)

        reg = ExtensionRegistry()
        with reg.attributed_to(source):
            require_capability(reg, MemoryBackendRegistry).memory_backend("ext_compact_mem", _FlushScopedMem, factory=_factory)
        return reg.build()

    snap_a = _build_snapshot("ext-a:install", "A")
    snap_b = _build_snapshot("ext-b:install", "B")
    orig_mem = get_memory_config()
    mem_cfg = MemoryConfig(enabled=True, manager_class="ext_compact_mem")
    app_cfg = AppConfig(
        models=[ModelConfig(name="default-model", display_name="Default", use="x:y", model="m")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=mem_cfg,
        summarization=SummarizationConfig(enabled=True),
    )

    monkeypatch.setattr(sm_module, "_build_summary_model", lambda _candidates, _cfg: (_FakeSummaryModel(), "default-model"))

    messages = [
        HumanMessage(content="Remember I use pytest everywhere", id="m1"),
        AIMessage(content="Noted.", id="m2"),
        HumanMessage(content="Now let's review the latest diff", id="m3"),
        AIMessage(content="Sure, let's look.", id="m4"),
        HumanMessage(content="Latest turn", id="m5"),
    ]
    metadata = {CHECKPOINT_AGENT_NAME_METADATA_KEY: DEFAULT_AGENT_NAME_METADATA_VALUE}

    try:
        reset_memory_manager()
        set_memory_config(mem_cfg)
        set_loaded_extensions(snap_b)
        assert get_memory_manager().tag == "B"

        # 1. Explicit extensions=snap_a routes pre-compaction flush strictly to A.
        result_explicit = await compact_thread_context(
            _FakeAccessor({"messages": list(messages)}, metadata=metadata),
            "thread-explicit",
            keep=("messages", 1),
            app_config=app_cfg,
            user_id="user-1",
            extensions=snap_a,
        )
        assert result_explicit.compacted is True

        # 2. Implicit bind_agent_build_extensions(snap_a) also routes strictly to A.
        with bind_agent_build_extensions(snap_a):
            result_bound = await compact_thread_context(
                _FakeAccessor({"messages": list(messages)}, metadata=metadata),
                "thread-bound",
                keep=("messages", 1),
                app_config=app_cfg,
                user_id="user-1",
            )
        assert result_bound.compacted is True

        assert flushes["B"] == []
        assert flushes["A"] == ["flush:thread-explicit", "flush:thread-bound"]
    finally:
        set_memory_config(orig_mem)
        reset_memory_manager()
        reset_loaded_extensions()


@pytest.mark.asyncio
async def test_threads_compact_route_forwards_app_extensions_snapshot(monkeypatch):
    """POST /api/threads/{id}/compact must pass request.app.state.extensions to compact_thread_context."""
    from contextlib import asynccontextmanager

    from app.gateway.routers import threads as threads_router
    from deerflow.extensions import ExtensionRegistry
    from deerflow.runtime.context_compaction import ThreadCompactionResult

    loaded = ExtensionRegistry().build()
    captured: dict[str, object] = {}

    @asynccontextmanager
    async def _noop_reserve(*_args, **_kwargs):
        yield

    async def _fake_compact(accessor, thread_id, **kwargs):
        captured["thread_id"] = thread_id
        captured.update(kwargs)
        return ThreadCompactionResult(thread_id=thread_id, compacted=True, removed_message_count=2, preserved_message_count=1, summary_updated=True, checkpoint_id="ckpt-2", total_tokens=10)

    monkeypatch.setattr(threads_router, "build_checkpoint_state_mutation_accessor", lambda *_a, **_kw: (object(), {}))
    monkeypatch.setattr("app.gateway.hitl_approval.reject_new_run_when_approval_pending", AsyncMock())
    monkeypatch.setattr(threads_router, "reserve_checkpoint_write", _noop_reserve)
    monkeypatch.setattr(threads_router, "prepare_share_copy_compaction", AsyncMock(return_value=True))
    monkeypatch.setattr(threads_router, "compact_thread_context", _fake_compact)
    monkeypatch.setattr(threads_router, "get_effective_user_id", lambda: "u1")

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(extensions=loaded)))
    body = threads_router.ThreadCompactRequest(force=True)
    response = await threads_router.compact_thread.__wrapped__("thread-route", body, request)

    assert response.compacted is True
    assert captured["extensions"] is loaded

    # Absent or non-LoadedExtensions state values must not be forwarded.
    captured.clear()
    request_no_ext = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(extensions=object())))
    response_no_ext = await threads_router.compact_thread.__wrapped__("thread-route", body, request_no_ext)
    assert response_no_ext.compacted is True
    assert "extensions" not in captured
