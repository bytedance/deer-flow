"""Provider construction may read credentials but must never block the host loop."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from deerflow_extension_api import ModelInvocationRequest, ModelMessage
from langchain_core.messages import AIMessage

from deerflow.extensions import model_invocation
from deerflow.extensions.model_access import ModelInvocationBudget, ModelInvocationGrant


@pytest.mark.asyncio
async def test_provider_construction_runs_off_loop(tmp_path, monkeypatch):
    credentials = tmp_path / "provider.txt"
    await asyncio.to_thread(credentials.write_text, "test-only", encoding="utf-8")
    threads = []

    def factory(name, *, app_config):
        assert credentials.read_text(encoding="utf-8") == "test-only"
        threads.append(threading.get_ident())
        return SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="ok")))

    monkeypatch.setattr(model_invocation, "create_chat_model", factory)
    invoker = model_invocation.HostModelInvoker(
        "example:install",
        ModelInvocationGrant(roles={"default": "model"}),
        ModelInvocationBudget(1),
        SimpleNamespace(get_model_config=lambda _: object()),
    )
    result = await invoker.invoke(ModelInvocationRequest([ModelMessage("user", "hello")]))
    assert result.content == "ok"
    assert threads and threads[0] != threading.get_ident()
    invoker.close()


@pytest.mark.asyncio
async def test_schema_subprocess_io_runs_off_loop(monkeypatch):
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content='{"label":"你好"}')))
    monkeypatch.setattr(model_invocation, "create_chat_model", lambda *args, **kwargs: model)
    invoker = model_invocation.HostModelInvoker(
        "example:install",
        ModelInvocationGrant(roles={"default": "model"}),
        ModelInvocationBudget(1),
        SimpleNamespace(get_model_config=lambda _: object()),
    )
    result = await invoker.invoke(
        ModelInvocationRequest(
            [ModelMessage("user", "hello")],
            response_schema={"type": "object", "properties": {"label": {"type": "string"}}},
        )
    )
    assert result.structured_output == {"label": "你好"}
    invoker.close()


@pytest.mark.asyncio
async def test_langfuse_metadata_injection_does_not_block_loop(monkeypatch):
    from deerflow.config.tracing_config import reset_tracing_config

    monkeypatch.setenv("LANGFUSE_TRACING", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    reset_tracing_config()
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="ok")))
    monkeypatch.setattr(model_invocation, "create_chat_model", lambda *args, **kwargs: model)
    invoker = model_invocation.HostModelInvoker(
        "example:install",
        ModelInvocationGrant(roles={"default": "host-model"}),
        ModelInvocationBudget(1),
        SimpleNamespace(get_model_config=lambda _: object()),
    )
    try:
        result = await invoker.invoke(ModelInvocationRequest([ModelMessage("user", "hello")]))
        assert result.content == "ok"
        metadata = model.ainvoke.call_args.kwargs["config"]["metadata"]
        assert metadata["langfuse_trace_name"] == "extension_model_invocation"
        assert "model:host-model" in metadata["langfuse_tags"]
    finally:
        invoker.close()
        reset_tracing_config()


@pytest.mark.asyncio
async def test_run_schema_checks_are_isolated_and_skip_model_for_direct_match(monkeypatch):
    from deerflow.runtime.runs import structured_output
    from deerflow.utils import model_schema

    threads = []
    popen = model_schema.subprocess.Popen

    def spawn(*args, **kwargs):
        threads.append(threading.get_ident())
        return popen(*args, **kwargs)

    model = AsyncMock()
    monkeypatch.setattr(model_schema.subprocess, "Popen", spawn)
    monkeypatch.setattr(structured_output, "run_oneshot_llm_detailed", model)
    schema = await structured_output.validate_final_response_schema({"type": "object", "required": ["label"]})
    output = await structured_output.format_final_response(schema, '{"label":"你好"}', app_config=object(), model_name="selected", thread_id="thread", journal=None)
    assert output == {"output_status": "ready", "structured_response": {"label": "你好"}}
    assert len(threads) == 2 and threading.get_ident() not in threads
    model.assert_not_awaited()
