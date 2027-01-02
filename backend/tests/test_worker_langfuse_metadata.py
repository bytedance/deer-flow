"""Integration test: worker.run_agent injects Langfuse trace metadata.

Verifies that the agent factory's resulting graph receives a
``RunnableConfig`` whose ``metadata`` carries the Langfuse reserved keys
(``langfuse_session_id`` / ``langfuse_user_id`` / ``langfuse_trace_name``).
"""

from __future__ import annotations

import asyncio

import pytest

from deerflow.runtime.runs.manager import RunRecord, RunStartOutcome
from deerflow.runtime.runs.schemas import DisconnectMode, RunStatus
from deerflow.runtime.runs.worker import RunContext, run_agent
from deerflow.trace_context import (
    DEERFLOW_TRACE_METADATA_KEY,
    request_trace_context,
)


class _FakeAgent:
    """Minimal LangGraph-like graph that captures the runnable config."""

    def __init__(self) -> None:
        self.captured_config: dict | None = None
        self.metadata: dict = {}
        # Worker may assign these attributes; need them to exist.
        self.checkpointer = None
        self.store = None
        self.interrupt_before_nodes: list[str] = []
        self.interrupt_after_nodes: list[str] = []

    async def astream(self, graph_input, *, config, stream_mode, **kwargs):
        self.captured_config = config
        # Empty async generator — no chunks produced.
        return
        yield  # pragma: no cover (makes this an async generator)


class _FakeRunManager:
    async def record_assembly_evidence(self, run_id: str, evidence: dict) -> None:
        assert evidence["run_id"] == run_id
        self.assembly_evidence = evidence

    async def try_start(self, _run_id: str) -> RunStartOutcome:
        return RunStartOutcome.started

    async def wait_for_prior_finalizing(self, *_args, **_kwargs) -> None:
        return None

    async def has_later_run(self, *_args, **_kwargs) -> bool:
        return False

    async def has_later_started_run(self, *_args, **_kwargs) -> bool:
        return False

    async def set_status(self, *_args, **_kwargs) -> None:
        return None

    async def set_status_if_not_cancelled(self, *_args, **_kwargs) -> None:
        await self.set_status(*_args, **_kwargs)
        return None

    async def update_model_name(self, *_args, **_kwargs) -> None:
        return None

    async def update_run_completion(self, *_args, **_kwargs) -> None:
        return None

    async def cleanup(self, *_args, **_kwargs) -> None:
        return None


class _FakeBridge:
    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []

    async def publish(self, _run_id, event, payload) -> None:
        self.events.append((event, payload))

    async def publish_end(self, _run_id) -> None:
        self.events.append(("end", None))

    async def cleanup(self, _run_id, *, delay: int = 0) -> None:
        return None


@pytest.fixture(autouse=True)
def _clear_tracing_env(monkeypatch):
    from deerflow.config.tracing_config import reset_tracing_config

    for name in ("LANGFUSE_TRACING", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    reset_tracing_config()
    yield
    reset_tracing_config()


@pytest.mark.asyncio
async def test_run_agent_injects_langfuse_metadata(monkeypatch):
    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    from deerflow.config.tracing_config import reset_tracing_config

    reset_tracing_config()

    fake_agent = _FakeAgent()

    def agent_factory(config):
        return fake_agent

    record = RunRecord(
        run_id="run-1",
        thread_id="thread-xyz",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
        model_name="gpt-4o",
    )
    record.abort_event = asyncio.Event()
    ctx = RunContext(checkpointer=None)

    with request_trace_context("gateway-trace-1"):
        await run_agent(
            _FakeBridge(),
            _FakeRunManager(),
            record,
            ctx=ctx,
            agent_factory=agent_factory,
            graph_input={"messages": []},
            config={"configurable": {"thread_id": "thread-xyz"}},
        )

    assert fake_agent.captured_config is not None, "astream was not invoked"
    metadata = fake_agent.captured_config.get("metadata") or {}
    assert metadata.get("langfuse_session_id") == "thread-xyz"
    # The worker should use the request user supplied by the autouse fixture.
    user_id = metadata.get("langfuse_user_id")
    assert user_id == "test-user-autouse", f"expected test-user-autouse, got {user_id}"
    assert metadata.get("langfuse_trace_name") == "lead-agent"
    assert metadata.get(DEERFLOW_TRACE_METADATA_KEY) == "gateway-trace-1"
    assert fake_agent.captured_config.get("context", {}).get(DEERFLOW_TRACE_METADATA_KEY) == "gateway-trace-1"
    tags = metadata.get("langfuse_tags") or []
    assert "model:gpt-4o" in tags


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_model", [None, "missing-model", "actual-model"])
async def test_run_agent_tags_the_effective_model(monkeypatch, requested_model):
    from langchain_core.callbacks import BaseCallbackHandler

    from deerflow.agents.lead_agent import agent as lead_agent_module
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig

    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    from deerflow.config.tracing_config import reset_tracing_config

    reset_tracing_config()
    fake_agent = _FakeAgent()
    app_config = AppConfig(
        models=[ModelConfig(name="actual-model", model="actual-model", use="langchain_openai:ChatOpenAI")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
    )
    selected_models = []
    callback = BaseCallbackHandler()

    def create_model(**kwargs):
        selected_models.append(kwargs["name"])
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", create_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: fake_agent)
    monkeypatch.setattr(lead_agent_module, "build_tracing_callbacks", lambda: [callback])

    def agent_factory(config):
        return lead_agent_module.assemble_lead_agent(config, app_config=app_config)

    record = RunRecord(
        run_id="run-effective-model",
        thread_id="thread-effective-model",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
        model_name=requested_model,
    )
    record.abort_event = asyncio.Event()

    await run_agent(
        _FakeBridge(),
        _FakeRunManager(),
        record,
        ctx=RunContext(checkpointer=None, app_config=app_config),
        agent_factory=agent_factory,
        graph_input={"messages": []},
        config={"configurable": {"thread_id": record.thread_id, "model_name": requested_model}},
    )

    assert selected_models == ["actual-model"]
    assert callback in fake_agent.captured_config["callbacks"]
    tags = fake_agent.captured_config["metadata"].get("langfuse_tags", [])
    assert "model:actual-model" in tags
    assert "model:missing-model" not in tags


class _ModelNameRecordingRunManager(_FakeRunManager):
    def __init__(self) -> None:
        self.model_name_updates: list[tuple[str, str | None]] = []

    async def update_model_name(self, run_id: str, model_name: str | None) -> None:
        self.model_name_updates.append((run_id, model_name))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested_model", "expected_updates"),
    [
        (None, [("run-persist-model", "actual-model")]),
        ("missing-model", [("run-persist-model", "actual-model")]),
        ("actual-model", []),
    ],
)
async def test_run_agent_persists_the_effective_model(monkeypatch, requested_model, expected_updates):
    """The run record stores the model that ran, including when none was requested (#3109)."""
    from deerflow.agents.lead_agent import agent as lead_agent_module
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig

    fake_agent = _FakeAgent()
    app_config = AppConfig(
        models=[ModelConfig(name="actual-model", model="actual-model", use="langchain_openai:ChatOpenAI")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
    )
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: fake_agent)

    def agent_factory(config):
        return lead_agent_module.assemble_lead_agent(config, app_config=app_config)

    record = RunRecord(
        run_id="run-persist-model",
        thread_id="thread-persist-model",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
        model_name=requested_model,
    )
    record.abort_event = asyncio.Event()
    run_manager = _ModelNameRecordingRunManager()

    await run_agent(
        _FakeBridge(),
        run_manager,
        record,
        ctx=RunContext(checkpointer=None, app_config=app_config),
        agent_factory=agent_factory,
        graph_input={"messages": []},
        config={"configurable": {"thread_id": record.thread_id, "model_name": requested_model}},
    )

    assert fake_agent.captured_config is not None, "astream was not invoked"
    assert run_manager.model_name_updates == expected_updates


@pytest.mark.asyncio
async def test_run_agent_uses_context_user_id_over_contextvar(monkeypatch):
    """A run carrying ``context.user_id`` traces to that user, not the contextvar.

    Internal-token callers invoke a run on behalf of an end user, so the
    ``_current_user`` ContextVar is never that end user. The caller instead
    carries the real owner in the run request's ``config['context']['user_id']``,
    which ``resolve_runtime_user_id(runtime)`` must prefer over the contextvar —
    even though conftest's autouse fixture injects ``test-user-autouse`` into it.
    """
    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    from deerflow.config.tracing_config import reset_tracing_config

    reset_tracing_config()

    fake_agent = _FakeAgent()

    def agent_factory(config):
        return fake_agent

    record = RunRecord(
        run_id="run-ctx-user",
        thread_id="thread-ctx",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
    )
    record.abort_event = asyncio.Event()
    ctx = RunContext(checkpointer=None)

    await run_agent(
        _FakeBridge(),
        _FakeRunManager(),
        record,
        ctx=ctx,
        agent_factory=agent_factory,
        graph_input={"messages": []},
        config={
            "configurable": {"thread_id": "thread-ctx"},
            "context": {"user_id": "real-end-user"},
        },
    )

    metadata = fake_agent.captured_config.get("metadata") or {}
    # context.user_id wins over the contextvar's ``test-user-autouse``.
    assert metadata.get("langfuse_user_id") == "real-end-user"


@pytest.mark.no_auto_user
@pytest.mark.asyncio
async def test_run_agent_falls_back_to_default_user_when_unset(monkeypatch):
    """An anonymous run still uses the default storage bucket for tracing."""
    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    from deerflow.config.tracing_config import reset_tracing_config
    from deerflow.runtime.user_context import get_current_user

    reset_tracing_config()
    assert get_current_user() is None

    fake_agent = _FakeAgent()

    def agent_factory(config):
        return fake_agent

    record = RunRecord(
        run_id="run-fallback",
        thread_id="thread-fb",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
    )
    record.abort_event = asyncio.Event()
    ctx = RunContext(checkpointer=None)

    await run_agent(
        _FakeBridge(),
        _FakeRunManager(),
        record,
        ctx=ctx,
        agent_factory=agent_factory,
        graph_input={"messages": []},
        config={"configurable": {"thread_id": "thread-fb"}},
    )

    metadata = fake_agent.captured_config.get("metadata") or {}
    assert metadata.get("langfuse_user_id") == "default"


@pytest.mark.asyncio
async def test_run_agent_preserves_caller_metadata_overrides(monkeypatch):
    """Caller-provided langfuse_* keys must NOT be overridden by the default injection."""
    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    from deerflow.config.tracing_config import reset_tracing_config

    reset_tracing_config()

    fake_agent = _FakeAgent()

    def agent_factory(config):
        return fake_agent

    record = RunRecord(
        run_id="run-2",
        thread_id="thread-default",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
    )
    record.abort_event = asyncio.Event()
    ctx = RunContext(checkpointer=None)

    await run_agent(
        _FakeBridge(),
        _FakeRunManager(),
        record,
        ctx=ctx,
        agent_factory=agent_factory,
        graph_input={"messages": []},
        config={
            "configurable": {"thread_id": "thread-default"},
            "metadata": {
                DEERFLOW_TRACE_METADATA_KEY: "explicit-deerflow-trace",
                "langfuse_session_id": "custom-session-id",
                "langfuse_user_id": "explicit-user",
            },
        },
    )

    metadata = fake_agent.captured_config.get("metadata") or {}
    # Caller-supplied keys win.
    assert metadata["langfuse_session_id"] == "custom-session-id"
    assert metadata["langfuse_user_id"] == "explicit-user"
    # ...except deerflow_trace_id, which the server issues. Honouring the
    # caller here would let the persisted run point at an id that matches
    # neither the response header nor the log lines for the same request.
    assert metadata[DEERFLOW_TRACE_METADATA_KEY] != "explicit-deerflow-trace"
    assert metadata[DEERFLOW_TRACE_METADATA_KEY] == fake_agent.captured_config["context"][DEERFLOW_TRACE_METADATA_KEY]
    # Worker still fills in keys that the caller didn't set.
    assert metadata["langfuse_trace_name"] == "lead-agent"


@pytest.mark.asyncio
async def test_run_agent_overwrites_caller_supplied_trace_id(monkeypatch):
    """The bound request trace is the only source. A ``deerflow_trace_id`` in
    the caller's metadata is replaced, not honoured, so the persisted run
    cannot disagree with the header and the logs from the same request."""
    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    from deerflow.config.tracing_config import reset_tracing_config

    reset_tracing_config()

    fake_agent = _FakeAgent()

    def agent_factory(config):
        return fake_agent

    record = RunRecord(
        run_id="run-header-override",
        thread_id="thread-header",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
    )
    record.abort_event = asyncio.Event()
    ctx = RunContext(checkpointer=None)

    with request_trace_context("header-trace-1"):
        await run_agent(
            _FakeBridge(),
            _FakeRunManager(),
            record,
            ctx=ctx,
            agent_factory=agent_factory,
            graph_input={"messages": []},
            config={
                "configurable": {"thread_id": "thread-header"},
                "metadata": {
                    DEERFLOW_TRACE_METADATA_KEY: "metadata-trace-ignored",
                },
            },
        )

    metadata = fake_agent.captured_config.get("metadata") or {}
    assert metadata[DEERFLOW_TRACE_METADATA_KEY] == "header-trace-1"
    assert fake_agent.captured_config.get("context", {}).get(DEERFLOW_TRACE_METADATA_KEY) == "header-trace-1"


@pytest.mark.asyncio
async def test_run_agent_skips_metadata_when_langfuse_disabled(monkeypatch):
    fake_agent = _FakeAgent()

    def agent_factory(config):
        return fake_agent

    record = RunRecord(
        run_id="run-3",
        thread_id="thread-noop",
        assistant_id="lead-agent",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
    )
    record.abort_event = asyncio.Event()
    ctx = RunContext(checkpointer=None)

    await run_agent(
        _FakeBridge(),
        _FakeRunManager(),
        record,
        ctx=ctx,
        agent_factory=agent_factory,
        graph_input={"messages": []},
        config={"configurable": {"thread_id": "thread-noop"}},
    )

    metadata = fake_agent.captured_config.get("metadata") or {}
    assert "langfuse_session_id" not in metadata
    assert "langfuse_user_id" not in metadata
    assert "langfuse_trace_name" not in metadata


@pytest.mark.asyncio
async def test_coordinator_agent_attaches_root_tracing_callbacks_for_worker_runs(monkeypatch):
    """Coordinator graphs pass ``attach_tracing=False`` on ``create_chat_model``
    and therefore must attach root tracing callbacks in ``build_coordinator_factory``
    just like ``_make_lead_agent``, so worker-injected Langfuse metadata and nested
    planner model spans are recorded under one graph trace."""
    from langchain_core.callbacks import BaseCallbackHandler
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from app.gateway import coordinator_agent
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.tracing_config import reset_tracing_config
    from deerflow.tracing import factory as tracing_factory

    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    reset_tracing_config()

    chain_starts: list[dict] = []
    model_starts: list[dict] = []

    class _RecordingHandler(BaseCallbackHandler):
        def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, metadata=None, **kwargs):
            chain_starts.append({"run_id": run_id, "parent_run_id": parent_run_id, "metadata": dict(metadata or {})})

        def on_chat_model_start(self, serialized, messages, *, run_id, parent_run_id=None, metadata=None, **kwargs):
            model_starts.append({"run_id": run_id, "parent_run_id": parent_run_id, "metadata": dict(metadata or {})})

    handler = _RecordingHandler()
    monkeypatch.setattr(tracing_factory, "_create_langfuse_handler", lambda _cfg: handler)

    class _PlannerChatModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "fake-planner"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            reply = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "submit_task_decision",
                        "id": "call_plan_1",
                        "args": {"tasks": [{"key": "step1", "objective": "Deliver result"}]},
                    }
                ],
            )
            return ChatResult(generations=[ChatGeneration(message=reply)])

    create_calls: list[dict] = []

    def _fake_create_chat_model(**kwargs):
        create_calls.append(kwargs)
        return _PlannerChatModel()

    monkeypatch.setattr(coordinator_agent, "create_chat_model", _fake_create_chat_model)

    submitted_plans: list[list[dict]] = []

    class _FakeWorkers:
        async def submit_task_decision(self, owner, task_id, execution_id, run_id, grant_id, plan):
            submitted_plans.append(plan)
            return ["child-task-1"]

        async def view(self, owner, task_id):
            return {"task": {"status": "running"}, "children": []}

    async def _allow_model(_app_config):
        return None

    app_config = AppConfig(
        models=[ModelConfig(name="planner-model", model="planner-model", use="langchain_openai:ChatOpenAI")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
    )
    coordinator_factory = coordinator_agent.build_coordinator_factory(
        _FakeWorkers(),
        "test-user-autouse",
        "task-coord-1",
        "exec-coord-1",
        "grant-coord-1",
        "worker-assistant",
        _allow_model,
    )

    record = RunRecord(
        run_id="run-coord-1",
        thread_id="thread-coord",
        assistant_id="coordinator-assistant",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
        model_name="planner-model",
    )
    record.abort_event = asyncio.Event()

    with request_trace_context("coord-trace-1"):
        await run_agent(
            _FakeBridge(),
            _FakeRunManager(),
            record,
            ctx=RunContext(checkpointer=None, app_config=app_config),
            agent_factory=coordinator_factory,
            graph_input={"messages": [HumanMessage(content="Plan the task")]},
            config={"configurable": {"thread_id": "thread-coord"}},
        )

    assert len(submitted_plans) == 1
    assert create_calls and create_calls[0]["attach_tracing"] is False
    root_chains = [event for event in chain_starts if event["parent_run_id"] is None]
    assert len(root_chains) == 1
    root_meta = root_chains[0]["metadata"]
    assert root_meta["langfuse_session_id"] == "thread-coord"
    assert root_meta["langfuse_user_id"] == "test-user-autouse"
    assert root_meta["langfuse_trace_name"] == "coordinator-assistant"
    assert root_meta[DEERFLOW_TRACE_METADATA_KEY] == "coord-trace-1"
    assert len(model_starts) == 1
    assert model_starts[0]["parent_run_id"] is not None


@pytest.mark.asyncio
async def test_coordinator_agent_redacts_pii_in_exported_langfuse_spans_and_model_request(monkeypatch):
    """With ``pii_redaction.enabled=True``, coordinator tracing must redact copies
    on both entry and exit so raw PII never appears in exported OpenTelemetry spans
    (root input/output or node spans) while keeping the caller's message unmutated."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langfuse import Langfuse
    from langfuse._client.resource_manager import LangfuseResourceManager
    from langfuse.langchain import CallbackHandler as LangfuseCallbackHandler
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from app.gateway import coordinator_agent
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.pii_redaction_config import PiiRedactionConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.tracing_config import reset_tracing_config
    from deerflow.tracing import factory as tracing_factory
    from deerflow.tracing.sanitization import make_sanitizing_callback_class

    public_key = "pk-lf-coord-pii-test"
    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", public_key)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-coord-pii-test")
    monkeypatch.setenv("DEER_FLOW_ENV", "staging")
    reset_tracing_config()

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    client = Langfuse(
        public_key=public_key,
        secret_key="sk-lf-coord-pii-test",
        host="http://127.0.0.1:9",
        tracer_provider=provider,
        span_exporter=InMemorySpanExporter(),
    )
    sanitized_cls = make_sanitizing_callback_class(LangfuseCallbackHandler)
    handler = sanitized_cls(public_key=public_key)
    monkeypatch.setattr(tracing_factory, "_create_langfuse_handler", lambda _cfg: handler)

    seen_model_messages: list[list[str]] = []

    class _PlannerChatModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "fake-planner"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            seen_model_messages.append([str(m.content) for m in messages])
            reply = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "submit_task_decision",
                        "id": "call_plan_pii_1",
                        "args": {"tasks": [{"key": "step1", "objective": "Follow up with contact"}]},
                    }
                ],
            )
            return ChatResult(generations=[ChatGeneration(message=reply)])

    monkeypatch.setattr(coordinator_agent, "create_chat_model", lambda **_kw: _PlannerChatModel())

    class _FakeWorkers:
        async def submit_task_decision(self, owner, task_id, execution_id, run_id, grant_id, plan):
            return ["child-task-1"]

        async def view(self, owner, task_id):
            return {"task": {"status": "running"}, "children": []}

    async def _allow_model(_app_config):
        return None

    app_config = AppConfig(
        models=[ModelConfig(name="planner-model", model="planner-model", use="langchain_openai:ChatOpenAI")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        pii_redaction=PiiRedactionConfig(enabled=True, token_secret="coord-trace-test-secret"),
    )
    coordinator_factory = coordinator_agent.build_coordinator_factory(
        _FakeWorkers(),
        "test-user-autouse",
        "task-coord-pii",
        "exec-coord-pii",
        "grant-coord-pii",
        "worker-assistant",
        _allow_model,
    )

    raw_email = "alice.secret@example.com"
    raw_message = HumanMessage(content=f"Send invoice to {raw_email}")
    record = RunRecord(
        run_id="run-coord-pii",
        thread_id="thread-coord-pii",
        assistant_id="coordinator-assistant",
        status=RunStatus.pending,
        on_disconnect=DisconnectMode.cancel,
        model_name="planner-model",
    )
    record.abort_event = asyncio.Event()

    try:
        with request_trace_context("coord-pii-trace-1"):
            await run_agent(
                _FakeBridge(),
                _FakeRunManager(),
                record,
                ctx=RunContext(checkpointer=None, app_config=app_config),
                agent_factory=coordinator_factory,
                graph_input={"messages": [raw_message]},
                config={"configurable": {"thread_id": "thread-coord-pii"}},
            )
        client.flush()
    finally:
        client.shutdown()
        LangfuseResourceManager._instances.pop(public_key, None)
        provider.shutdown()

    # Underlying caller state stays untouched.
    assert raw_message.content == f"Send invoice to {raw_email}"

    # Planner model received the redacted placeholder instead of the raw email.
    assert len(seen_model_messages) == 1
    assert raw_email not in seen_model_messages[0][1]
    assert "[EMAIL_" in seen_model_messages[0][1]

    spans = exporter.get_finished_spans()
    spans_by_name = {span.name: span for span in spans}
    for expected_name in ("coordinator-assistant", "plan", "next_node", "submit_task_decision"):
        assert expected_name in spans_by_name, f"missing span {expected_name}; got {sorted(spans_by_name)}"

    # Every exported span must be free of the raw email, on both input and output.
    for span in spans:
        attrs = dict(span.attributes or {})
        for key, value in attrs.items():
            assert raw_email not in str(value), f"raw PII leaked in span {span.name!r} attribute {key!r}"

    # Root input/output and node inputs carry the redacted placeholder.
    root_attrs = dict(spans_by_name["coordinator-assistant"].attributes or {})
    assert "[EMAIL_" in str(root_attrs.get("langfuse.observation.input", ""))
    assert "[EMAIL_" in str(root_attrs.get("langfuse.observation.output", ""))
    for node_name in ("plan", "next_node", "submit_task_decision"):
        node_attrs = dict(spans_by_name[node_name].attributes or {})
        assert "[EMAIL_" in str(node_attrs.get("langfuse.observation.input", "")), node_name

    # Root trace attribution remains intact.
    assert root_attrs.get("user.id") == "test-user-autouse"
    assert root_attrs.get("session.id") == "thread-coord-pii"
    assert root_attrs.get("langfuse.trace.name") == "coordinator-assistant"
    assert {"model:planner-model", "env:staging"}.issubset(set(root_attrs.get("langfuse.trace.tags") or ()))
    assert root_attrs.get(f"langfuse.trace.metadata.{DEERFLOW_TRACE_METADATA_KEY}") == "coord-pii-trace-1"
