"""Tests for deerflow.tracing.factory."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from deerflow.tracing import factory as tracing_factory
from deerflow.tracing.sanitization import (
    is_computer_observation_message,
    make_sanitizing_callback_class,
    strip_computer_observation_batches,
)


@pytest.fixture(autouse=True)
def clear_tracing_env(monkeypatch):
    from deerflow.config.tracing_config import reset_tracing_config

    for name in (
        "LANGSMITH_TRACING",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_TRACING",
        "LANGSMITH_API_KEY",
        "LANGCHAIN_API_KEY",
        "LANGSMITH_PROJECT",
        "LANGCHAIN_PROJECT",
        "LANGSMITH_ENDPOINT",
        "LANGCHAIN_ENDPOINT",
        "LANGFUSE_TRACING",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_BASE_URL",
        "MONOCLE_TRACING",
        "MONOCLE_EXPORTERS",
        "OKAHU_API_KEY",
        "OTEL_TRACING",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
        "OTEL_SERVICE_NAME",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_tracing_config()
    yield
    reset_tracing_config()


def test_build_tracing_callbacks_returns_empty_list_when_disabled(monkeypatch):
    monkeypatch.setattr(tracing_factory, "validate_enabled_tracing_providers", lambda: None)
    monkeypatch.setattr(tracing_factory, "get_enabled_tracing_providers", lambda: [])

    callbacks = tracing_factory.build_tracing_callbacks()

    assert callbacks == []


def test_build_tracing_callbacks_creates_langsmith_and_langfuse(monkeypatch):
    class FakeLangSmithTracer:
        def __init__(self, *, project_name: str):
            self.project_name = project_name

    class FakeLangfuseHandler:
        def __init__(self, *, public_key: str):
            self.public_key = public_key

    monkeypatch.setattr(tracing_factory, "get_enabled_tracing_providers", lambda: ["langsmith", "langfuse"])
    monkeypatch.setattr(tracing_factory, "validate_enabled_tracing_providers", lambda: None)
    monkeypatch.setattr(
        tracing_factory,
        "get_tracing_config",
        lambda: type(
            "Cfg",
            (),
            {
                "langsmith": type("LangSmithCfg", (), {"project": "smith-project"})(),
                "langfuse": type(
                    "LangfuseCfg",
                    (),
                    {
                        "secret_key": "sk-lf-test",
                        "public_key": "pk-lf-test",
                        "host": "https://langfuse.example.com",
                    },
                )(),
            },
        )(),
    )
    monkeypatch.setattr(tracing_factory, "_create_langsmith_tracer", lambda cfg: FakeLangSmithTracer(project_name=cfg.project))
    monkeypatch.setattr(
        tracing_factory,
        "_create_langfuse_handler",
        lambda cfg: FakeLangfuseHandler(public_key=cfg.public_key),
    )

    callbacks = tracing_factory.build_tracing_callbacks()

    assert len(callbacks) == 2
    assert callbacks[0].project_name == "smith-project"
    assert callbacks[1].public_key == "pk-lf-test"


def test_build_tracing_callbacks_raises_when_enabled_provider_fails(monkeypatch):
    monkeypatch.setattr(tracing_factory, "get_enabled_tracing_providers", lambda: ["langfuse"])
    monkeypatch.setattr(tracing_factory, "validate_enabled_tracing_providers", lambda: None)
    monkeypatch.setattr(
        tracing_factory,
        "get_tracing_config",
        lambda: type(
            "Cfg",
            (),
            {
                "langfuse": type(
                    "LangfuseCfg",
                    (),
                    {"secret_key": "sk-lf-test", "public_key": "pk-lf-test", "host": "https://langfuse.example.com"},
                )(),
            },
        )(),
    )
    monkeypatch.setattr(tracing_factory, "_create_langfuse_handler", lambda cfg: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="Langfuse tracing initialization failed"):
        tracing_factory.build_tracing_callbacks()


def test_build_tracing_callbacks_raises_for_explicitly_enabled_misconfigured_provider(monkeypatch):
    from deerflow.config.tracing_config import reset_tracing_config

    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    reset_tracing_config()

    with pytest.raises(ValueError, match="LANGFUSE_PUBLIC_KEY"):
        tracing_factory.build_tracing_callbacks()


def test_build_tracing_callbacks_creates_otel_handler(monkeypatch):
    class FakeOtelHandler:
        def __init__(self, *, endpoint: str):
            self.endpoint = endpoint

    otel_config = types.SimpleNamespace(endpoint="http://collector:4318/v1/traces", service_name="deer-flow")
    monkeypatch.setattr(tracing_factory, "get_enabled_tracing_providers", lambda: ["otel"])
    monkeypatch.setattr(tracing_factory, "validate_enabled_tracing_providers", lambda: None)
    monkeypatch.setattr(tracing_factory, "get_tracing_config", lambda: types.SimpleNamespace(otel=otel_config))
    monkeypatch.setattr(tracing_factory, "_create_otel_handler", lambda cfg: FakeOtelHandler(endpoint=cfg.endpoint))

    callbacks = tracing_factory.build_tracing_callbacks()

    assert len(callbacks) == 1
    assert callbacks[0].endpoint == "http://collector:4318/v1/traces"


def test_build_tracing_callbacks_raises_for_otel_without_endpoint(monkeypatch):
    from deerflow.config.tracing_config import reset_tracing_config

    monkeypatch.setenv("OTEL_TRACING", "true")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    reset_tracing_config()

    with pytest.raises(ValueError, match="OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        tracing_factory.build_tracing_callbacks()


def test_create_otel_handler_returns_genai_callback_handler(monkeypatch):
    from deerflow.tracing import otel as otel_module

    fake_tracer = object()
    monkeypatch.setattr(otel_module, "get_otel_tracer", lambda cfg: fake_tracer)

    handler = tracing_factory._create_otel_handler(types.SimpleNamespace(endpoint="http://collector:4318/v1/traces", service_name="deer-flow", capture_content=True))

    assert isinstance(handler, otel_module.OtelGenAiCallbackHandler)
    assert handler._capture_content is True


def test_create_langfuse_handler_initializes_client_before_handler(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class FakeLangfuse:
        def __init__(self, **kwargs):
            calls.append(("client", kwargs))

    class FakeCallbackHandler:
        def __init__(self, **kwargs):
            calls.append(("handler", kwargs))

    fake_langfuse_module = types.ModuleType("langfuse")
    fake_langfuse_module.Langfuse = FakeLangfuse
    fake_langfuse_langchain_module = types.ModuleType("langfuse.langchain")
    fake_langfuse_langchain_module.CallbackHandler = FakeCallbackHandler
    monkeypatch.setitem(sys.modules, "langfuse", fake_langfuse_module)
    monkeypatch.setitem(sys.modules, "langfuse.langchain", fake_langfuse_langchain_module)

    cfg = type(
        "LangfuseCfg",
        (),
        {
            "secret_key": "sk-lf-test",
            "public_key": "pk-lf-test",
            "host": "https://langfuse.example.com",
        },
    )()

    tracing_factory._create_langfuse_handler(cfg)

    assert calls == [
        (
            "client",
            {
                "secret_key": "sk-lf-test",
                "public_key": "pk-lf-test",
                "host": "https://langfuse.example.com",
            },
        ),
        (
            "handler",
            {
                "public_key": "pk-lf-test",
            },
        ),
    ]


def test_is_computer_observation_message_and_strip_batches():
    from langchain_core.load import dumpd
    from langchain_core.messages import AIMessage, HumanMessage

    from deerflow.computer.middleware import COMPUTER_OBSERVATION_MARKER_KEY

    normal_human = HumanMessage(content="hello")
    normal_ai = AIMessage(content="hi")
    tagged_human = HumanMessage(
        content="secret screen",
        additional_kwargs={COMPUTER_OBSERVATION_MARKER_KEY: True, "hide_from_ui": True},
    )
    false_tagged = HumanMessage(
        content="not observation",
        additional_kwargs={COMPUTER_OBSERVATION_MARKER_KEY: False},
    )
    flat_mapping = {"role": "user", "additional_kwargs": {COMPUTER_OBSERVATION_MARKER_KEY: True}}
    dumped_mapping = dumpd(tagged_human)
    malformed_mapping = {"additional_kwargs": None, "kwargs": "not-a-mapping"}

    assert is_computer_observation_message(tagged_human) is True
    assert is_computer_observation_message(flat_mapping) is True
    assert is_computer_observation_message(dumped_mapping) is True
    assert is_computer_observation_message(normal_human) is False
    assert is_computer_observation_message(false_tagged) is False
    assert is_computer_observation_message(malformed_mapping) is False
    assert is_computer_observation_message("plain string") is False

    inner_batch = [normal_human, tagged_human, normal_ai]
    outer_batches = [inner_batch]
    stripped = strip_computer_observation_batches(outer_batches)

    assert stripped == [[normal_human, normal_ai]]
    assert stripped is not outer_batches
    assert stripped[0] is not inner_batch
    assert inner_batch == [normal_human, tagged_human, normal_ai]


@pytest.mark.asyncio
async def test_make_sanitizing_callback_class_preserves_sync_and_async_and_caches():
    import inspect

    from langchain_core.messages import HumanMessage

    from deerflow.computer.middleware import COMPUTER_OBSERVATION_MARKER_KEY

    class SyncHandler:
        def __init__(self) -> None:
            self.seen: list[list[Any]] = []

        def on_chat_model_start(self, serialized, messages, **kwargs):
            self.seen.append(messages)
            return "sync-ok"

    class AsyncHandler:
        def __init__(self) -> None:
            self.seen: list[list[Any]] = []

        async def on_chat_model_start(self, serialized, messages, **kwargs):
            self.seen.append(messages)
            return "async-ok"

    sync_cls = make_sanitizing_callback_class(SyncHandler)
    assert make_sanitizing_callback_class(SyncHandler) is sync_cls
    assert make_sanitizing_callback_class(sync_cls) is sync_cls
    assert not inspect.iscoroutinefunction(sync_cls.on_chat_model_start)

    async_cls = make_sanitizing_callback_class(AsyncHandler)
    assert make_sanitizing_callback_class(AsyncHandler) is async_cls
    assert make_sanitizing_callback_class(async_cls) is async_cls
    assert inspect.iscoroutinefunction(async_cls.on_chat_model_start)

    keep = HumanMessage(content="keep")
    drop = HumanMessage(content="drop", additional_kwargs={COMPUTER_OBSERVATION_MARKER_KEY: True})

    sync_instance = sync_cls()
    assert sync_instance.on_chat_model_start({}, [[keep, drop]]) == "sync-ok"
    assert sync_instance.seen == [[[keep]]]

    async_instance = async_cls()
    assert await async_instance.on_chat_model_start({}, [[keep, drop]]) == "async-ok"
    assert async_instance.seen == [[[keep]]]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_tracing_callbacks_strip_computer_observations_while_model_receives_them(monkeypatch, mode):
    import base64
    import json

    import langfuse
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.tracers import langchain as langsmith_tracer_mod
    from langchain_core.tracers.langchain import LangChainTracer
    from langfuse.langchain import CallbackHandler as LangfuseCallbackHandler
    from opentelemetry import trace as otel_trace
    from pydantic import Field

    from deerflow.computer.backend import Frame
    from deerflow.computer.fake import FakeComputerBackend
    from deerflow.computer.middleware import ComputerObservationMiddleware
    from deerflow.computer.session import (
        ComputerScope,
        ComputerSessionKey,
        StoredObservation,
        get_computer_session_manager,
        reset_computer_session_manager,
    )
    from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY

    screen_text = "SYNTHETIC_SECRET_SCREEN_TEXT_9911"
    png_bytes = b"\x89PNG\r\n\x1a\nSYNTHETIC_PNG_PAYLOAD"
    png_b64 = base64.b64encode(png_bytes).decode("ascii")
    expected_data_url = f"data:image/png;base64,{png_b64}"

    class _RecordingFakeChatModel(BaseChatModel):
        received_batches: list[list[BaseMessage]] = Field(default_factory=list)

        @property
        def _llm_type(self) -> str:
            return "openai-chat"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.received_batches.append(list(messages))
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])

        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            self.received_batches.append(list(messages))
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])

    class _FakeObservation:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload
            self._otel_span = otel_trace.INVALID_SPAN
            self.trace_id = "trace-offline-1"

        def update(self, **kwargs):
            return self

        def end(self):
            return self

    recorded_langfuse_observations: list[dict[str, Any]] = []

    class _FakeLangfuseClient:
        def start_observation(self, **kwargs):
            recorded_langfuse_observations.append(kwargs)
            return _FakeObservation(kwargs)

    class _StubLangfuseInit:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    recorded_langsmith_runs: list[dict[str, Any]] = []

    class _FakeLangSmithClient:
        def create_run(self, **kwargs):
            recorded_langsmith_runs.append(kwargs)

        def update_run(self, *args, **kwargs):
            return None

    langfuse_cb_module = sys.modules[LangfuseCallbackHandler.__module__]
    monkeypatch.setattr(langfuse, "Langfuse", _StubLangfuseInit)
    monkeypatch.setattr(langfuse_cb_module, "get_client", lambda **kwargs: _FakeLangfuseClient())
    monkeypatch.setattr(langsmith_tracer_mod, "get_client", lambda: _FakeLangSmithClient())

    langfuse_cfg = types.SimpleNamespace(
        secret_key="sk-lf-offline",
        public_key="pk-lf-offline",
        host="https://langfuse.example.com",
    )
    langsmith_cfg = types.SimpleNamespace(project="smith-offline")

    langfuse_handler = tracing_factory._create_langfuse_handler(langfuse_cfg)
    langsmith_tracer = tracing_factory._create_langsmith_tracer(langsmith_cfg)
    copied_tracer = langsmith_tracer.copy_with_metadata_defaults(metadata={"k": "v"})

    assert isinstance(langfuse_handler, LangfuseCallbackHandler)
    assert isinstance(langsmith_tracer, LangChainTracer)
    assert isinstance(copied_tracer, LangChainTracer)
    assert isinstance(copied_tracer, type(langsmith_tracer))

    class _SimpleModelRequest:
        def __init__(self, messages, *, runtime, model) -> None:
            self.messages = list(messages)
            self.runtime = runtime
            self.model = model

        def override(self, **kwargs):
            return _SimpleModelRequest(
                kwargs.get("messages", self.messages),
                runtime=kwargs.get("runtime", self.runtime),
                model=kwargs.get("model", self.model),
            )

    reset_computer_session_manager()
    try:
        manager = get_computer_session_manager()
        key = ComputerSessionKey(user_id="u-trace", thread_id="t-trace", thread_incarnation="inc-trace")
        session, _ = await manager.start(
            key,
            backend_factory=lambda _lease: FakeComputerBackend(name="remote_cua", target_id="http://box:3211"),
            backend_name="remote_cua",
            scope=ComputerScope.FULL,
            ttl_seconds=600,
            idle_timeout_seconds=600,
        )
        session.record(
            StoredObservation(
                snapshot_id="obs_trace_1",
                tool_call_id="tc_obs_trace_1",
                kind="window",
                text=screen_text,
                truncated=False,
                frame=Frame(data=png_bytes, mime_type="image/png", width=16, height=16),
                window_id=7,
                backend_ref="s00000001",
                epoch=0,
                created_at=1.0,
            )
        )

        model = _RecordingFakeChatModel()
        middleware = ComputerObservationMiddleware(supports_vision=True, max_frames=2)
        runtime = types.SimpleNamespace(
            context={
                "user_id": "u-trace",
                "thread_id": "t-trace",
                THREAD_INCARNATION_CONTEXT_KEY: "inc-trace",
            }
        )
        base_messages = [
            HumanMessage(content="Inspect desktop"),
            AIMessage(
                content="",
                tool_calls=[{"name": "computer_observe", "args": {"window_id": 7}, "id": "tc_obs_trace_1", "type": "tool_call"}],
            ),
            ToolMessage(content='{"snapshot_id": "obs_trace_1"}', tool_call_id="tc_obs_trace_1", name="computer_observe"),
        ]
        request = _SimpleModelRequest(base_messages, runtime=runtime, model=model)
        callbacks = [langfuse_handler, langsmith_tracer]

        if mode == "sync":
            middleware.wrap_model_call(
                request,
                lambda req: model.invoke(req.messages, config={"callbacks": callbacks}),
            )
            middleware.wrap_model_call(
                request,
                lambda req: model.invoke(req.messages, config={"callbacks": [copied_tracer]}),
            )
        else:
            await middleware.awrap_model_call(
                request,
                lambda req: model.ainvoke(req.messages, config={"callbacks": callbacks}),
            )
            await middleware.awrap_model_call(
                request,
                lambda req: model.ainvoke(req.messages, config={"callbacks": [copied_tracer]}),
            )

        # 1. Model received the full observation text and base64 PNG image_url.
        assert len(model.received_batches) == 2
        for model_messages in model.received_batches:
            assert len(model_messages) == 4
            serialized_model_messages = json.dumps([msg.model_dump() for msg in model_messages])
            assert screen_text in serialized_model_messages
            assert expected_data_url in serialized_model_messages

        # 2. Langfuse generation input has zero screen text or PNG payload, and keeps normal messages.
        assert len(recorded_langfuse_observations) == 1
        langfuse_input = recorded_langfuse_observations[0]["input"]
        langfuse_dump = json.dumps(langfuse_input, default=str)
        assert screen_text not in langfuse_dump
        assert png_b64 not in langfuse_dump
        assert "SYNTHETIC_PNG_PAYLOAD" not in langfuse_dump
        assert "Inspect desktop" in langfuse_dump
        assert "obs_trace_1" in langfuse_dump
        assert len(langfuse_input) == 3

        # 3. LangSmith recorded runs (both primary and copied tracer) strip the observation and keep normal messages.
        assert len(recorded_langsmith_runs) == 2
        assert recorded_langsmith_runs[1]["extra"]["metadata"]["k"] == "v"
        for run_payload in recorded_langsmith_runs:
            run_inputs = run_payload["inputs"]
            assert len(run_inputs["messages"]) == 1
            assert len(run_inputs["messages"][0]) == 3
            smith_dump = json.dumps(run_inputs, default=str)
            assert screen_text not in smith_dump
            assert png_b64 not in smith_dump
            assert "SYNTHETIC_PNG_PAYLOAD" not in smith_dump
            assert "Inspect desktop" in smith_dump
            assert "obs_trace_1" in smith_dump
    finally:
        reset_computer_session_manager()
