"""HTTP/runtime lifecycle E2E tests for the Gateway-owned runs API.

These tests keep the external model out of scope while exercising the real
FastAPI app, auth middleware, lifespan-created runtime dependencies,
``start_run()``, ``run_agent()``, StreamBridge, checkpointer, run store, and
thread metadata store.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import queue
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import bcrypt
import httpx
import pytest
import uvicorn
from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
from langchain_core.messages import AIMessage, HumanMessage

from deerflow.runtime.checkpoint_state import build_state_mutation_graph

pytestmark = pytest.mark.no_auto_user


_MINIMAL_CONFIG_YAML = """\
log_level: info
models:
  - name: fake-test-model
    display_name: Fake Test Model
    use: langchain_openai:ChatOpenAI
    model: gpt-4o-mini
    api_key: $OPENAI_API_KEY
    base_url: $OPENAI_API_BASE
sandbox:
  use: deerflow.sandbox.local:LocalSandboxProvider
agents_api:
  enabled: true
title:
  enabled: false
memory:
  enabled: false
database:
  backend: sqlite
run_events:
  backend: memory
"""


class _RunController:
    """Cross-thread controls for the fake async agent."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.checkpoint_written = threading.Event()
        self.cancelled = threading.Event()
        self.release = threading.Event()
        self.instances: list[_ScriptedAgent] = []


class _ScriptedAgent:
    """Deterministic runtime double for lifecycle-only tests.

    This is intentionally not a full LangGraph graph. Tests that need
    controllable blocking, cancellation, and rollback checkpoints use the small
    ``run_agent`` surface they exercise: ``astream()``, checkpointer/store
    attachment, metadata, and interrupt node attributes. The real lead-agent
    graph/tool dispatch path is covered separately by
    ``test_stream_run_executes_real_lead_agent_setup_agent_business_path``.
    """

    def __init__(
        self,
        controller: _RunController,
        *,
        title: str,
        answer: str,
        block_after_first_chunk: bool = False,
        block_before_checkpoint: bool = False,
        write_title: bool = True,
    ) -> None:
        self.controller = controller
        self.title = title
        self.answer = answer
        self.block_after_first_chunk = block_after_first_chunk
        self.block_before_checkpoint = block_before_checkpoint
        self.write_title = write_title
        self.checkpointer: Any | None = None
        self.store: Any | None = None
        self.metadata = {"model_name": "fake-test-model"}
        self.interrupt_before_nodes = None
        self.interrupt_after_nodes = None
        self.model = FakeToolCallingModel(responses=[AIMessage(content=self.answer)])
        # Gateway read paths consume graph-materialized snapshots
        # (``aget_state``/``get_state_history``), so the double delegates those
        # reads to a real state-only graph bound to the same checkpointer.
        self._state_graph = build_state_mutation_graph("scripted_state", "full")

    def _bound_state_graph(self):
        self._state_graph.checkpointer = self.checkpointer
        self._state_graph.store = self.store
        return self._state_graph

    async def aget_state(self, config):
        return await self._bound_state_graph().aget_state(config)

    def get_state(self, config):
        return self._bound_state_graph().get_state(config)

    async def aget_state_history(self, config, **kwargs):
        async for snapshot in self._bound_state_graph().aget_state_history(config, **kwargs):
            yield snapshot

    def get_state_history(self, config, **kwargs):
        yield from self._bound_state_graph().get_state_history(config, **kwargs)

    async def astream(self, graph_input, config=None, stream_mode=None, subgraphs=False):
        del subgraphs
        self.controller.started.set()

        try:
            thread_id = _thread_id_from_config(config)
            if self.block_before_checkpoint:
                while not self.controller.release.is_set():
                    await asyncio.sleep(0.05)
            human_text = _last_human_text(graph_input)
            human = HumanMessage(content=human_text)
            ai = await self.model.ainvoke([human], config=config)
            state = {"messages": [human.model_dump(), ai.model_dump()]}
            if self.write_title:
                state["title"] = self.title

            if self.checkpointer is not None:
                await _write_checkpoint(self.checkpointer, thread_id=thread_id, state=state, metadata=config["metadata"])
            self.controller.checkpoint_written.set()

            yield _stream_item_for_mode(stream_mode, state)

            if self.block_after_first_chunk:
                while not self.controller.release.is_set():
                    await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            # Catch cancellation arriving anywhere in the body — including the
            # `await ainvoke()` / `_write_checkpoint()` / `yield` points between
            # ``started.set()`` and the original inner ``try`` — so tests that
            # wait for ``cancelled`` after issuing ``POST /cancel`` no longer
            # race with cancellation arriving early.
            self.controller.cancelled.set()
            raise


def _make_agent_factory(controller: _RunController, **agent_kwargs):
    def factory(*, config):
        del config
        agent = _ScriptedAgent(controller, **agent_kwargs)
        controller.instances.append(agent)
        return agent

    return factory


def _build_fake_setup_agent_model(agent_name: str):
    """Patch target for lead_agent.agent.create_chat_model.

    The graph, tool registry, ToolNode dispatch, and setup_agent implementation
    remain production code; this fake only replaces the external LLM call.
    """

    def fake_create_chat_model(*args: Any, **kwargs: Any) -> FakeToolCallingModel:
        del args, kwargs
        return build_single_tool_call_model(
            tool_name="setup_agent",
            tool_args={
                "soul": f"# Runtime Business E2E\n\nAgent name: {agent_name}",
                "description": "runtime lifecycle business path",
            },
            tool_call_id="call_runtime_business_1",
            final_text=f"Created {agent_name} through the real setup_agent tool.",
        )

    return fake_create_chat_model


@pytest.fixture
def isolated_deer_flow_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "deer-flow-home"
    home.mkdir()
    monkeypatch.setenv("DEER_FLOW_HOME", str(home))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-key-not-used")
    monkeypatch.setenv("OPENAI_API_BASE", "https://example.invalid")

    staged_config = tmp_path / "config.yaml"
    staged_config.write_text(_MINIMAL_CONFIG_YAML, encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(staged_config))

    staged_extensions_config = tmp_path / "extensions_config.json"
    staged_extensions_config.write_text('{"mcpServers": {}, "skills": {}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(staged_extensions_config))
    return home


def _reset_process_singletons(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear runtime singletons that depend on this test's temporary config.

    The Gateway app/lifespan path reads process-wide caches before wiring
    request-scoped dependencies. These E2E tests stage a temporary
    ``config.yaml``/``extensions_config.json`` and ``DEER_FLOW_HOME``, so the
    caches below must be reset before app creation:

    - app_config / extensions_config: parsed config file caches.
    - paths: ``DEER_FLOW_HOME``-derived filesystem paths.
    - persistence.engine: SQLAlchemy engine/session factory for the sqlite dir.
    - app.gateway.deps: cached local auth provider/repository.

    A shared public reset helper would be cleaner long-term; this test keeps
    the reset boundary explicit because the PR is focused on runtime lifecycle
    coverage rather than config-cache API cleanup.
    """

    from app.gateway import deps as deps_module
    from deerflow.config import app_config as app_config_module
    from deerflow.config import extensions_config as extensions_config_module
    from deerflow.config import paths as paths_module
    from deerflow.persistence import engine as engine_module

    for module, attr, value in (
        (app_config_module, "_app_config", None),
        (app_config_module, "_app_config_path", None),
        (app_config_module, "_app_config_mtime", None),
        (app_config_module, "_app_config_is_custom", False),
        (extensions_config_module, "_extensions_config", None),
        (paths_module, "_paths_singleton", None),
        (paths_module, "_paths", None),
        (engine_module, "_engine", None),
        (engine_module, "_session_factory", None),
        (deps_module, "_cached_local_provider", None),
        (deps_module, "_cached_repo", None),
    ):
        monkeypatch.setattr(module, attr, value, raising=False)


def _preserve_process_config_singletons(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore config singletons mutated as a side effect of AppConfig loading.

    ``AppConfig.from_file()`` calls ``_apply_singleton_configs()``, which pushes
    nested config sections into module-level caches used by middlewares, tool
    selection, and runtime providers. Snapshotting those attributes with
    ``monkeypatch`` lets pytest restore the pre-test values during teardown, so
    loading the isolated test config does not leak into later tests.
    """

    from deerflow.config import (
        agents_api_config,
        checkpointer_config,
        guardrails_config,
        memory_config,
        stream_bridge_config,
        subagents_config,
        summarization_config,
        title_config,
        tool_search_config,
    )

    for module, attr in (
        (title_config, "_title_config"),
        (summarization_config, "_summarization_config"),
        (memory_config, "_memory_config"),
        (agents_api_config, "_agents_api_config"),
        (subagents_config, "_subagents_config"),
        (tool_search_config, "_tool_search_config"),
        (guardrails_config, "_guardrails_config"),
        (checkpointer_config, "_checkpointer_config"),
        (stream_bridge_config, "_stream_bridge_config"),
    ):
        monkeypatch.setattr(module, attr, getattr(module, attr), raising=False)


@pytest.fixture
def isolated_app(isolated_deer_flow_home: Path, monkeypatch: pytest.MonkeyPatch):
    _preserve_process_config_singletons(monkeypatch)
    _reset_process_singletons(monkeypatch)

    from deerflow.config import app_config as app_config_module

    cfg = app_config_module.get_app_config()
    cfg.database.sqlite_dir = str(isolated_deer_flow_home / "db")

    from app.gateway.app import create_app

    return create_app()


def test_lifespan_uses_sqlite_store_from_database_config(isolated_app):
    """Gateway startup must bind LangGraph Store to the unified database backend."""
    from langgraph.store.sqlite.aio import AsyncSqliteStore
    from starlette.testclient import TestClient

    with TestClient(isolated_app):
        assert isinstance(isolated_app.state.store, AsyncSqliteStore)


@pytest.fixture
def isolated_app_with_title(isolated_deer_flow_home: Path, monkeypatch: pytest.MonkeyPatch):
    config_path = isolated_deer_flow_home.parent / "config-title-enabled.yaml"
    config_path.write_text(_MINIMAL_CONFIG_YAML.replace("title:\n  enabled: false", "title:\n  enabled: true"), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(config_path))

    _preserve_process_config_singletons(monkeypatch)
    _reset_process_singletons(monkeypatch)

    from deerflow.config import app_config as app_config_module

    cfg = app_config_module.get_app_config()
    cfg.database.sqlite_dir = str(isolated_deer_flow_home / "db")

    from app.gateway.app import create_app

    return create_app()


def _register_user(client, *, email: str = "runtime-e2e@example.com") -> str:
    # Registration is setup here. Keep real hashes with a fresh salt per user,
    # and leave the production work factor to the auth suite.
    with patch("app.gateway.auth.password.bcrypt", wraps=bcrypt) as hasher:
        hasher.gensalt = partial(bcrypt.gensalt, rounds=4)
        response = client.post(
            "/api/v1/auth/register",
            json={"email": email, "password": "very-strong-password-123"},
        )
    assert response.status_code == 201, response.text
    csrf_token = client.cookies.get("csrf_token")
    assert csrf_token
    return csrf_token


def _create_thread(client, csrf_token: str) -> str:
    thread_id = str(uuid.uuid4())
    response = client.post(
        "/api/threads",
        json={"thread_id": thread_id, "metadata": {"purpose": "runtime-lifecycle-e2e"}},
        headers={"X-CSRF-Token": csrf_token},
    )
    assert response.status_code == 200, response.text
    return thread_id


def _run_body(**overrides) -> dict[str, Any]:
    body: dict[str, Any] = {
        "assistant_id": "lead_agent",
        "input": {"messages": [{"role": "user", "content": "Run lifecycle E2E prompt"}]},
        "config": {"recursion_limit": 50},
        "stream_mode": ["values"],
    }
    body.update(overrides)
    return body


def _drain_stream(response, *, timeout: float = 10.0, max_bytes: int = 1024 * 1024) -> str:
    chunks: queue.Queue[bytes | BaseException | object] = queue.Queue()
    sentinel = object()

    def read_stream() -> None:
        try:
            for chunk in response.iter_bytes():
                chunks.put(chunk)
                if b"event: end" in chunk:
                    break
        except BaseException as exc:  # pragma: no cover - reported in the main test thread
            chunks.put(exc)
        finally:
            chunks.put(sentinel)

    reader = threading.Thread(target=read_stream, daemon=True)
    reader.start()

    deadline = time.monotonic() + timeout
    body = b""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"SSE stream did not finish within {timeout}s; transcript tail={body[-4000:].decode('utf-8', errors='replace')}")
        try:
            chunk = chunks.get(timeout=remaining)
        except queue.Empty as exc:
            raise AssertionError(f"SSE stream did not produce data within {timeout}s; transcript tail={body[-4000:].decode('utf-8', errors='replace')}") from exc
        if chunk is sentinel:
            break
        if isinstance(chunk, BaseException):
            raise AssertionError("SSE reader failed") from chunk
        body += chunk
        if b"event: end" in body:
            break
        if len(body) >= max_bytes:
            raise AssertionError(f"SSE stream exceeded {max_bytes} bytes without event: end")
    if b"event: end" not in body:
        raise AssertionError(f"SSE stream closed before event: end; transcript tail={body[-4000:].decode('utf-8', errors='replace')}")
    return body.decode("utf-8", errors="replace")


def _parse_sse(transcript: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for raw_frame in transcript.split("\n\n"):
        frame = raw_frame.strip()
        if not frame or frame.startswith(":"):
            continue
        parsed: dict[str, Any] = {}
        for line in frame.splitlines():
            if line.startswith("event: "):
                parsed["event"] = line.removeprefix("event: ")
            elif line.startswith("data: "):
                payload = line.removeprefix("data: ")
                parsed["data"] = json.loads(payload)
            elif line.startswith("id: "):
                parsed["id"] = line.removeprefix("id: ")
        if parsed:
            events.append(parsed)
    return events


def _run_id_from_response(response) -> str:
    location = response.headers.get("content-location", "")
    assert location, "run stream response must include Content-Location"
    return location.rstrip("/").split("/")[-1]


def _wait_for_status(client, thread_id: str, run_id: str, status: str, *, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/threads/{thread_id}/runs/{run_id}")
        assert response.status_code == 200, response.text
        last = response.json()
        if last["status"] == status:
            return last
        time.sleep(0.05)
    raise AssertionError(f"Run {run_id} did not reach {status!r}; last={last!r}")


def _wait_for_thread_title(client, thread_id: str, expected_title: str, *, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/threads/{thread_id}")
        assert response.status_code == 200, response.text
        last = response.json()
        if last.get("values", {}).get("title") == expected_title:
            return last
        time.sleep(0.05)
    raise AssertionError(f"Thread {thread_id} did not reach title {expected_title!r}; last={last!r}")


def _wait_for_search_title(client, csrf_token: str, thread_id: str, expected_title: str, *, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    last_match: dict | None = None
    while time.monotonic() < deadline:
        response = client.post("/api/threads/search", json={"limit": 20}, headers={"X-CSRF-Token": csrf_token})
        assert response.status_code == 200, response.text
        matching = [item for item in response.json() if item["thread_id"] == thread_id]
        if matching:
            last_match = matching[0]
            if last_match.get("values", {}).get("title") == expected_title:
                return last_match
        time.sleep(0.05)
    raise AssertionError(f"Search result for {thread_id} did not reach title {expected_title!r}; last={last_match!r}")


def _thread_id_from_config(config: dict | None) -> str:
    config = config or {}
    context = config.get("context") if isinstance(config.get("context"), dict) else {}
    configurable = config.get("configurable") if isinstance(config.get("configurable"), dict) else {}
    thread_id = context.get("thread_id") or configurable.get("thread_id")
    assert thread_id, f"runtime config did not contain thread_id: {config!r}"
    return str(thread_id)


def _last_human_text(graph_input: dict) -> str:
    messages = graph_input.get("messages") or []
    if not messages:
        return ""
    last = messages[-1]
    content = getattr(last, "content", last)
    if isinstance(content, str):
        return content
    return str(content)


async def _write_checkpoint(checkpointer: Any, *, thread_id: str, state: dict[str, Any], metadata: dict[str, Any] | None = None) -> None:
    from langgraph.checkpoint.base import empty_checkpoint

    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = dict(state)
    checkpoint["channel_versions"] = {key: 1 for key in state}
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    metadata = {
        **(metadata or {}),
        "source": "loop",
        "step": 1,
        "writes": {"scripted_agent": {"title": state.get("title"), "message_count": len(state.get("messages", []))}},
        "parents": {},
    }

    result = checkpointer.aput(config, checkpoint, metadata, {})
    if inspect.isawaitable(result):
        await result


def _stream_item_for_mode(stream_mode: Any, state: dict[str, Any]) -> Any:
    if isinstance(stream_mode, list):
        # ``run_agent`` passes a list when multiple modes/subgraphs are active.
        return stream_mode[0], state
    return state


def test_stream_run_completes_and_persists_runtime_state(isolated_app):
    """A streaming run should traverse the real runtime and leave state behind."""
    from starlette.testclient import TestClient

    controller = _RunController()
    factory = _make_agent_factory(
        controller,
        title="Lifecycle E2E",
        answer="Lifecycle complete.",
    )

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        TestClient(isolated_app) as client,
    ):
        csrf_token = _register_user(client)
        thread_id = _create_thread(client, csrf_token)

        with client.stream(
            "POST",
            f"/api/threads/{thread_id}/runs/stream",
            json=_run_body(),
            headers={"X-CSRF-Token": csrf_token},
        ) as response:
            assert response.status_code == 200, response.read().decode()
            run_id = _run_id_from_response(response)
            transcript = _drain_stream(response)

        events = _parse_sse(transcript)
        assert [event["event"] for event in events] == ["metadata", "values", "end"]
        assert events[0]["data"] == {"run_id": run_id, "thread_id": thread_id}
        assert events[1]["data"]["title"] == "Lifecycle E2E"
        assert events[1]["data"]["messages"][-1]["content"] == "Lifecycle complete."

        run = client.get(f"/api/threads/{thread_id}/runs/{run_id}")
        assert run.status_code == 200, run.text
        assert run.json()["status"] == "success"

        thread = client.get(f"/api/threads/{thread_id}")
        assert thread.status_code == 200, thread.text
        assert thread.json()["status"] == "idle"
        assert thread.json()["values"]["title"] == "Lifecycle E2E"

        messages = client.get(f"/api/threads/{thread_id}/runs/{run_id}/messages")
        assert messages.status_code == 200, messages.text
        message_events = messages.json()["data"]
        event_types = [row["event_type"] for row in message_events]
        assert "llm.human.input" in event_types
        assert "llm.ai.response" in event_types
        assert any(row["content"]["content"] == "Run lifecycle E2E prompt" for row in message_events if row["event_type"] == "llm.human.input")
        assert any(row["content"]["content"] == "Lifecycle complete." for row in message_events if row["event_type"] == "llm.ai.response")


_CONFIG_SECTION_ERROR = "invalid_run_config_section"
_NON_STRING_AGENT_DETAIL = "Invalid agent_name: expected a string, got int."


_MALFORMED_RUN_BODIES = {
    "configurable-list": ({"config": {"configurable": [1]}}, 422, _CONFIG_SECTION_ERROR),
    "configurable-string": ({"config": {"configurable": "ab"}}, 422, _CONFIG_SECTION_ERROR),
    "configurable-pairs": ({"config": {"configurable": [["k", "v"]]}}, 422, _CONFIG_SECTION_ERROR),
    "context-list": ({"config": {"context": [1]}}, 422, _CONFIG_SECTION_ERROR),
    "both-sections": ({"config": {"context": "x", "configurable": [1]}}, 422, _CONFIG_SECTION_ERROR),
    "assistant-id-characters": (
        {"assistant_id": "bad name!"},
        422,
        "Invalid assistant_id 'bad name!': must contain only letters, digits, and hyphens after normalization.",
    ),
    "assistant-id-blank": (
        {"assistant_id": "   "},
        422,
        "Invalid assistant_id '   ': must contain only letters, digits, and hyphens after normalization.",
    ),
    "configurable-agent-name": ({"config": {"configurable": {"agent_name": 1}}}, 422, _NON_STRING_AGENT_DETAIL),
    "config-context-agent-name": ({"config": {"context": {"agent_name": 1}}}, 422, _NON_STRING_AGENT_DETAIL),
    "context-agent-name": ({"context": {"agent_name": 1}}, 422, _NON_STRING_AGENT_DETAIL),
    "context-agent-missing": ({"context": {"agent_name": "ghost-agent"}}, 422, "Agent 'ghost-agent' not found"),
    "tool-calls-string": (
        {"input": {"messages": [{"role": "user", "content": "hi"}, {"role": "ai", "content": "", "tool_calls": "x"}]}},
        400,
        "Invalid message at input.messages[1]",
    ),
}


@pytest.mark.parametrize("route", ["thread", "stateless"])
def test_malformed_run_body_is_rejected_before_a_run_is_created(isolated_app, route):
    """Bodies the request model accepts must still fail as client errors.

    Each shape used to escape run admission as an unmapped exception and
    answer 500. The thread route also proves nothing was admitted. No request
    here leaves state behind, so one Gateway start checks every shape.
    """
    from starlette.testclient import TestClient

    controller = _RunController()
    factory = _make_agent_factory(controller, title="Rejected", answer="never")

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        TestClient(isolated_app, raise_server_exceptions=False) as client,
    ):
        csrf_token = _register_user(client)
        thread_id = _create_thread(client, csrf_token)
        path = f"/api/threads/{thread_id}/runs/wait" if route == "thread" else "/api/runs/wait"

        for case, (overrides, status_code, detail) in _MALFORMED_RUN_BODIES.items():
            response = client.post(path, json=_run_body(**overrides), headers={"X-CSRF-Token": csrf_token})

            assert response.status_code == status_code, (case, response.text)
            body = response.json()
            if detail == _CONFIG_SECTION_ERROR:
                assert [error["type"] for error in body["detail"]] == [_CONFIG_SECTION_ERROR], case
            else:
                assert body == {"detail": detail}, case
            assert not controller.started.is_set(), case
            runs = client.get(f"/api/threads/{thread_id}/runs")
            assert runs.status_code == 200, (case, runs.text)
            assert runs.json() == [], case


@pytest.mark.parametrize("assistant_id", ["bad name!", "   ", "a/b", "../etc"])
def test_thread_create_rejects_an_assistant_id_that_names_no_agent(isolated_app, assistant_id):
    """Such an id used to be stored, and every state read of the thread then answered 500."""
    from starlette.testclient import TestClient

    with TestClient(isolated_app, raise_server_exceptions=False) as client:
        csrf_token = _register_user(client)
        thread_id = str(uuid.uuid4())

        response = client.post(
            "/api/threads",
            json={"thread_id": thread_id, "assistant_id": assistant_id},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 422, response.text
        [error] = response.json()["detail"]
        assert error["loc"] == ["body", "assistant_id"]
        assert f"Invalid assistant_id {assistant_id!r}" in error["msg"]
        assert client.portal.call(partial(isolated_app.state.thread_store.get, thread_id, user_id=None)) is None


@pytest.mark.parametrize("assistant_id", [None, "", "lead_agent", "Research_Agent"])
def test_thread_create_keeps_a_valid_assistant_id_as_sent(isolated_app, assistant_id):
    from starlette.testclient import TestClient

    with TestClient(isolated_app, raise_server_exceptions=False) as client:
        csrf_token = _register_user(client)
        thread_id = str(uuid.uuid4())

        response = client.post(
            "/api/threads",
            json={"thread_id": thread_id, "assistant_id": assistant_id},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200, response.text
        assert client.portal.call(partial(isolated_app.state.thread_store.get, thread_id, user_id=None))["assistant_id"] == assistant_id
        assert client.get(f"/api/threads/{thread_id}/state").status_code == 200


def test_thread_recorded_with_an_invalid_assistant_id_stays_readable(isolated_app):
    """A record written before creation validated assistant_id must not keep answering 500."""
    from starlette.testclient import TestClient

    with TestClient(isolated_app, raise_server_exceptions=False) as client:
        csrf_token = _register_user(client)
        user_id = client.get("/api/v1/auth/me").json()["id"]
        thread_id = str(uuid.uuid4())
        client.portal.call(partial(isolated_app.state.thread_store.create, thread_id, assistant_id="bad name!", user_id=user_id))
        state = {"messages": [HumanMessage(content="hello", id="legacy-human")], "title": "Legacy thread"}
        client.portal.call(partial(_write_checkpoint, isolated_app.state.checkpointer, thread_id=thread_id, state=state))

        thread = client.get(f"/api/threads/{thread_id}")
        thread_state = client.get(f"/api/threads/{thread_id}/state")
        history = client.post(f"/api/threads/{thread_id}/history", json={}, headers={"X-CSRF-Token": csrf_token})

        assert thread.status_code == 200, thread.text
        assert thread.json()["values"]["title"] == "Legacy thread"
        assert thread_state.status_code == 200, thread_state.text
        assert thread_state.json()["values"]["title"] == "Legacy thread"
        assert history.status_code == 200, history.text
        assert [entry["values"]["title"] for entry in history.json()] == ["Legacy thread"]


@pytest.mark.parametrize(
    "assistant_id,expected",
    [("bad name!", None), ("   ", None), ("a/b", None), ("../etc", None), (None, None), ("", ""), ("lead_agent", "lead_agent"), ("Research_Agent", "Research_Agent"), ("ghost-agent", "ghost-agent")],
)
def test_branch_inherits_only_a_valid_assistant_id(isolated_app, assistant_id, expected):
    """Branches must not copy invalid legacy ids into a newly created metadata row."""
    from starlette.testclient import TestClient

    with TestClient(isolated_app, raise_server_exceptions=False) as client:
        csrf_token = _register_user(client)
        user_id = client.get("/api/v1/auth/me").json()["id"]
        thread_id = str(uuid.uuid4())
        client.portal.call(partial(isolated_app.state.thread_store.create, thread_id, assistant_id=assistant_id, user_id=user_id))
        state = {
            "messages": [HumanMessage(content="hello", id="legacy-human"), AIMessage(content="answer", id="legacy-answer")],
            "title": "Legacy thread",
        }
        client.portal.call(partial(_write_checkpoint, isolated_app.state.checkpointer, thread_id=thread_id, state=state))

        branch = client.post(
            f"/api/threads/{thread_id}/branches",
            json={"message_id": "legacy-answer"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert branch.status_code == 200, branch.text
        branch_id = branch.json()["thread_id"]
        source_record = client.portal.call(partial(isolated_app.state.thread_store.get, thread_id, user_id=user_id))
        branch_record = client.portal.call(partial(isolated_app.state.thread_store.get, branch_id, user_id=user_id))
        assert source_record["assistant_id"] == assistant_id
        assert branch_record["assistant_id"] == expected
        assert branch_record["user_id"] == user_id
        assert branch.json()["parent_thread_id"] == thread_id

        branch_state = client.get(f"/api/threads/{branch_id}/state")
        assert branch_state.status_code == 200, branch_state.text
        assert [message["id"] for message in branch_state.json()["values"]["messages"]] == ["legacy-human", "legacy-answer"]


def test_stream_run_executes_real_lead_agent_setup_agent_business_path(isolated_app, isolated_deer_flow_home: Path):
    """A runtime stream should execute real lead-agent business code and tools."""
    from starlette.testclient import TestClient

    agent_name = "runtime-business-agent"

    with (
        patch(
            "deerflow.agents.lead_agent.agent.create_chat_model",
            new=_build_fake_setup_agent_model(agent_name),
        ),
        TestClient(isolated_app) as client,
    ):
        csrf_token = _register_user(client, email="business-e2e@example.com")
        auth_user_id = client.get("/api/v1/auth/me").json()["id"]
        thread_id = _create_thread(client, csrf_token)

        body = _run_body(
            input={
                "messages": [
                    {
                        "role": "user",
                        "content": f"Create a custom agent named {agent_name}.",
                    }
                ]
            },
            context={
                "agent_name": agent_name,
                "is_bootstrap": True,
                "thinking_enabled": False,
                "is_plan_mode": False,
                "subagent_enabled": False,
            },
        )

        with client.stream(
            "POST",
            f"/api/threads/{thread_id}/runs/stream",
            json=body,
            headers={"X-CSRF-Token": csrf_token},
        ) as response:
            assert response.status_code == 200, response.read().decode()
            run_id = _run_id_from_response(response)
            transcript = _drain_stream(response, timeout=20.0)

        events = _parse_sse(transcript)
        event_names = [event["event"] for event in events]
        assert "metadata" in event_names
        assert "error" not in event_names, transcript
        assert event_names[-1] == "end"

        run = _wait_for_status(client, thread_id, run_id, "success", timeout=10.0)
        assert run["assistant_id"] == "lead_agent"

        expected_soul = isolated_deer_flow_home / "users" / auth_user_id / "agents" / agent_name / "SOUL.md"
        assert expected_soul.exists(), f"setup_agent did not write SOUL.md. tmp tree: {sorted(str(p.relative_to(isolated_deer_flow_home)) for p in isolated_deer_flow_home.rglob('SOUL.md'))}"
        assert f"Agent name: {agent_name}" in expected_soul.read_text(encoding="utf-8")
        assert not (isolated_deer_flow_home / "users" / "default" / "agents" / agent_name).exists()


@pytest.mark.parametrize(("mode", "nodes"), [("full", ["model"]), ("delta", "*")], ids=["full-model", "delta-all"])
def test_pre_model_breakpoint_preserves_new_prompt_in_existing_history(isolated_app, mode, nodes):
    from starlette.testclient import TestClient

    from deerflow.config.app_config import get_app_config

    get_app_config().database.checkpoint_channel_mode = mode
    model = FakeToolCallingModel(responses=[AIMessage(content="First answer"), AIMessage(content="Second answer")])
    with patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model), TestClient(isolated_app) as client:
        token = _register_user(client)
        headers = {"X-CSRF-Token": token}
        root = f"/api/threads/{_create_thread(client, token)}"
        body = _run_body(context={"thinking_enabled": False, "is_plan_mode": False, "subagent_enabled": False})
        client.post(f"{root}/runs/wait", json=body, headers=headers).raise_for_status()
        prompt = {"messages": [{"role": "user", "content": "Second question"}]}
        paused = client.post(f"{root}/runs/stream", json={**body, "input": prompt, "interrupt_before": nodes}, headers=headers).raise_for_status()
        paused_id = _run_id_from_response(paused)
        assert client.get(f"{root}/state").raise_for_status().json()["next"]
        assert client.get(f"{root}/runs/{paused_id}").raise_for_status().json()["message_count"] == 1
        client.post(f"{root}/runs/wait", json={**body, "input": None}, headers=headers).raise_for_status()
        page = client.get(f"{root}/messages/page").raise_for_status().json()["data"]
        assert [row["content"]["content"] for row in page] == ["Run lifecycle E2E prompt", "First answer", "Second question", "Second answer"]
        assert page[2]["run_id"] == paused_id and page[3]["run_id"] != paused_id


# Every pair of values from the four dimensions appears in at least one case.
@pytest.mark.parametrize(
    ("resume_input", "endpoint", "interrupt_at", "checkpoint_mode"),
    [
        ("null", "", "interrupt_before", "delta"),
        ("sdk-omitted", "", "interrupt_after", "full"),
        ("null", "/wait", "interrupt_after", "delta"),
        ("sdk-omitted", "/wait", "interrupt_before", "full"),
        ("null", "/stream", "interrupt_before", "full"),
        ("sdk-omitted", "/stream", "interrupt_after", "delta"),
    ],
)
def test_static_breakpoint_resumes_with_null_input(isolated_app, checkpoint_mode, interrupt_at, endpoint, resume_input, caplog):
    from starlette.testclient import TestClient

    from deerflow.config.app_config import get_app_config

    get_app_config().database.checkpoint_channel_mode = checkpoint_mode
    model = FakeToolCallingModel(responses=[AIMessage(content="One model call."), AIMessage(content="Repeated model call.")])
    with (
        patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model),
        TestClient(isolated_app) as client,
    ):
        assert isolated_app.state.mcp_task_repo is not None
        csrf_token = _register_user(client)
        thread_id = _create_thread(client, csrf_token)
        headers = {"X-CSRF-Token": csrf_token}
        path = f"/api/threads/{thread_id}/runs"
        body = _run_body(
            context={"thinking_enabled": False, "is_plan_mode": False, "subagent_enabled": False},
            **{interrupt_at: ["model"]},
        )
        paused = client.post(f"{path}/wait", json=body, headers=headers)
        assert paused.status_code == 200, paused.text
        state = client.get(f"/api/threads/{thread_id}/state").json()
        assert state["next"], state
        if interrupt_at == "interrupt_before":
            assert "model" in state["next"]
            assert not any(message["type"] == "ai" for message in state["values"]["messages"])
        else:
            assert state["values"]["messages"][-1]["content"] == "One model call."

        if resume_input == "null":
            resumed = client.post(f"{path}{endpoint}", json={**body, "input": None}, headers=headers)
            assert resumed.status_code == 200, resumed.text
            if not endpoint:
                _wait_for_status(client, thread_id, resumed.json()["run_id"], "success")
            elif endpoint == "/stream":
                assert not any(event["event"] == "error" for event in _parse_sse(resumed.text)), resumed.text
        else:
            import httpx
            from langgraph_sdk.client import SyncLangGraphClient

            def send_to_gateway(request):
                assert "input" not in json.loads(request.content)
                return client.request(request.method, f"/api{request.url.path}", content=request.content, headers=dict(request.headers))

            with httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(send_to_gateway)) as transport:
                sdk = SyncLangGraphClient(transport)
                options = {"context": body["context"], interrupt_at: ["model"], "headers": headers, "input": None}
                if not endpoint:
                    run = sdk.runs.create(thread_id, "lead_agent", **options)
                    _wait_for_status(client, thread_id, run["run_id"], "success")
                elif endpoint == "/wait":
                    # Gateway does not accept the SDK's optional raise_error field.
                    result = sdk.runs.wait(thread_id, "lead_agent", raise_error=None, **options)
                    assert "__error__" not in result, result
                else:
                    events = list(sdk.runs.stream(thread_id, "lead_agent", stream_mode=["values"], **options))
                    assert not any(event.event == "error" for event in events), events
        state = client.get(f"/api/threads/{thread_id}/state").json()
        assert state["next"] == [], state
        replies = [message["content"] for message in state["values"]["messages"] if message["type"] == "ai"]
        assert replies == ["One model call."]
        page = client.get(f"/api/threads/{thread_id}/messages/page").raise_for_status().json()["data"]
        assert [row["content"]["content"] for row in page if row["event_type"] == "llm.human.input"] == ["Run lifecycle E2E prompt"]
        assert "failed to project MCP task state" not in caplog.text


@pytest.mark.parametrize("checkpoint_mode", ["full", "delta"])
def test_final_response_schema_is_scoped_to_the_completed_root_turn(isolated_app, checkpoint_mode):
    from starlette.testclient import TestClient

    from deerflow.config.app_config import get_app_config

    get_app_config().database.checkpoint_channel_mode = checkpoint_mode
    result = {"message": "x" * 2200 + "<think>literal</think>", "id": 9007199254740993, "score": 0.1}
    model = build_single_tool_call_model(tool_name="ask_clarification", tool_args={"question": "Which one?", "clarification_type": "missing_info"}, final_text=json.dumps(result))
    model.responses.append(AIMessage(content="Unrelated answer"))
    schema = {"type": "object", "required": ["message"], "properties": {"message": {"type": "string"}}}
    with (
        patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model),
        patch("deerflow.utils.oneshot_llm.create_chat_model") as extra_model,
        TestClient(isolated_app) as client,
    ):
        token = _register_user(client)
        headers = {"X-CSRF-Token": token}
        root = f"/api/threads/{_create_thread(client, token)}"
        body = _run_body(context={"thinking_enabled": False, "final_response_schema": schema})
        question = client.post(f"{root}/runs/wait", json=body, headers=headers).raise_for_status().json()
        assert question["output_status"] == "needs_input" and "structured_response" not in question

        answer = {**body, "input": {"messages": [{"role": "user", "content": "The first."}]}}
        keyed = {**headers, "Idempotency-Key": "answer"}
        response = client.post(f"{root}/runs/stream", json=answer, headers=keyed).raise_for_status()
        assert '"structured_response"' not in response.text and '"final_response_schema"' not in response.text
        location = response.headers["content-location"]
        detail = client.get(location).raise_for_status().json()
        assert detail["status"] == "success" and detail["output_status"] == "ready"
        assert detail["structured_response"] == result
        cursor = next(line.removeprefix("id: ") for line in response.text.splitlines() if line.startswith("id: "))
        replay = client.get(f"{location}/stream", headers={"Last-Event-ID": cursor}).raise_for_status()
        assert "event: end" in replay.text and '"structured_response"' not in replay.text
        assert '"final_response_schema"' not in json.dumps(detail["kwargs"])
        assert all("structured_response" not in item for item in client.get(f"{root}/runs").json())

        later = client.post(f"{root}/runs/wait", json=_run_body(), headers=headers).raise_for_status().json()
        assert "output_status" not in later and "structured_response" not in later
        assert later["messages"][-1]["content"] == "Unrelated answer"
        retry = client.post(f"{root}/runs/wait", json=answer, headers=keyed).raise_for_status().json()
        assert retry["structured_response"] == result and "messages" not in retry
        extra_model.assert_not_called()


@pytest.mark.parametrize(("token", "rounded"), [("9007199254740993.0", 9007199254740992), ("1e23", 99999999999999991611392)])
def test_structured_output_rejects_rounding_in_schema_and_answer(isolated_app, token, rounded):
    from starlette.testclient import TestClient

    answer = f'{{"id":{token}}}'
    model = FakeToolCallingModel(responses=[AIMessage(content=answer)])
    schema = {"type": "object", "properties": {"id": {"const": rounded}}}
    body = _run_body(context={"final_response_schema": schema})
    with (
        patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model),
        patch("deerflow.utils.oneshot_llm.create_chat_model") as formatter,
        TestClient(isolated_app) as client,
    ):
        csrf = _register_user(client)
        path = f"/api/threads/{_create_thread(client, csrf)}/runs/wait"
        headers = {"X-CSRF-Token": csrf, "Idempotency-Key": "numeric-id", "Content-Type": "application/json"}
        # Send the literal token before the HTTP client can round it to the other ID.
        raw = json.dumps(body).replace(str(rounded), token)
        assert client.post(path, content=raw, headers=headers).status_code == 422
        result = client.post(path, json=body, headers=headers).raise_for_status().json()
        assert result["messages"][-1]["content"] == answer
        retry = client.post(path, json=body, headers=headers).raise_for_status().json()
        assert retry == {"status": "success", "error": None, "output_status": "invalid"}
        assert result["output_status"] == "invalid" and "structured_response" not in result
        formatter.assert_not_called()


def test_structured_output_survives_gateway_restart(isolated_app):
    from starlette.testclient import TestClient

    model = FakeToolCallingModel(responses=[AIMessage(content="Created r-42.")])
    formatted = FakeToolCallingModel(responses=[AIMessage(content='{"id":"r-42"}')])
    body = _run_body(context={"final_response_schema": {"type": "object", "required": ["id"]}})
    with patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model), patch("deerflow.utils.oneshot_llm.create_chat_model", return_value=formatted) as formatter:
        with TestClient(isolated_app) as client:
            csrf = _register_user(client)
            thread = _create_thread(client, csrf)
            path = f"/api/threads/{thread}/runs"
            headers = {"X-CSRF-Token": csrf, "Idempotency-Key": "create-resource"}
            rid = client.post(path, json=body, headers=headers).raise_for_status().json()["run_id"]
            detail = _wait_for_status(client, thread, rid, "success", timeout=15)
            assert detail["output_status"] == "ready" and detail["structured_response"] == {"id": "r-42"}
            cookies = dict(client.cookies)
        with TestClient(isolated_app) as restarted:
            restarted.cookies.update(cookies)
            assert restarted.get(f"{path}/{rid}").raise_for_status().json()["structured_response"] == {"id": "r-42"}
            retry = restarted.post(f"{path}/wait", json=body, headers=headers).raise_for_status().json()
            assert retry == {"status": "success", "error": None, "output_status": "ready", "structured_response": {"id": "r-42"}}
            state = restarted.get(f"/api/threads/{thread}/state").raise_for_status().json()["values"]
            assert state["messages"][-1]["content"] == "Created r-42."
            assert "structured_response" not in state
        formatter.assert_called_once()


@pytest.mark.parametrize("route", ["thread", "stateless"])
@pytest.mark.parametrize("checkpoint_mode", ["full", "delta"])
def test_wait_returns_own_checkpoint_after_next_run(isolated_app, monkeypatch, route, checkpoint_mode):
    from starlette.testclient import TestClient

    from app.gateway.routers import runs, thread_runs
    from deerflow.config.app_config import get_app_config

    get_app_config().database.checkpoint_channel_mode = checkpoint_mode
    model = FakeToolCallingModel(responses=[AIMessage(content="Answer A"), AIMessage(content="Answer B")])
    with patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model), TestClient(isolated_app) as client:
        headers = {"X-CSRF-Token": _register_user(client)}
        thread_id = _create_thread(client, headers["X-CSRF-Token"])
        path = f"/api/threads/{thread_id}/runs/wait" if route == "thread" else "/api/runs/wait"
        body = _run_body(config={"configurable": {"thread_id": thread_id}}, context={"thinking_enabled": False, "subagent_enabled": False})
        router = thread_runs if route == "thread" else runs
        wait = router.wait_for_run_completion

        async def finish_b_before_a_reads(*args, **kwargs):
            completed = await wait(*args, **kwargs)
            monkeypatch.setattr(router, "wait_for_run_completion", wait)
            second = await asyncio.to_thread(client.post, path, json=body, headers=headers)
            assert second.status_code == 200, second.text
            assert second.json()["messages"][-1]["content"] == "Answer B"
            return completed

        monkeypatch.setattr(router, "wait_for_run_completion", finish_b_before_a_reads)
        first = client.post(path, json=body, headers=headers)
        assert first.status_code == 200, first.text
        assert first.json()["messages"][-1]["content"] == "Answer A"
        head = client.get(f"/api/threads/{thread_id}/state").json()
        assert head["values"]["messages"][-1]["content"] == "Answer B"


@pytest.mark.parametrize("checkpoint_mode", ["full", "delta"])
def test_null_input_does_not_start_a_new_turn(isolated_app, checkpoint_mode):
    from starlette.testclient import TestClient

    from deerflow.config.app_config import get_app_config

    get_app_config().database.checkpoint_channel_mode = checkpoint_mode
    model = FakeToolCallingModel(responses=[AIMessage(content="Original answer."), AIMessage(content="Unexpected repeat.")])
    with patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model), TestClient(isolated_app) as client:
        headers = {"X-CSRF-Token": _register_user(client)}
        thread_id = _create_thread(client, headers["X-CSRF-Token"])
        path = f"/api/threads/{thread_id}/runs/wait"
        body = _run_body(context={"thinking_enabled": False, "is_plan_mode": False, "subagent_enabled": False})
        empty = client.post(path, json={**body, "input": None}, headers=headers)
        assert empty.status_code == 200, empty.text
        assert "__error__" in empty.json(), empty.text
        assert not client.get(f"/api/threads/{thread_id}/state").json()["values"].get("messages")

        completed = client.post(path, json=body, headers=headers)
        assert completed.status_code == 200 and "__error__" not in completed.json(), completed.text
        resumed = client.post(path, json={**body, "input": None}, headers=headers)
        assert resumed.status_code == 200 and "__error__" not in resumed.json(), resumed.text
        messages = client.get(f"/api/threads/{thread_id}/state").json()["values"]["messages"]
        assert [m["content"] for m in messages if m["type"] == "ai"] == ["Original answer."]


def test_cancel_interrupt_stops_running_background_run(isolated_app):
    """HTTP cancel?action=interrupt should stop the worker and persist interruption."""
    from starlette.testclient import TestClient

    controller = _RunController()
    factory = _make_agent_factory(
        controller,
        title="Interrupt candidate",
        answer="This run should be interrupted.",
        block_after_first_chunk=True,
    )

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        TestClient(isolated_app) as client,
    ):
        csrf_token = _register_user(client, email="interrupt-e2e@example.com")
        thread_id = _create_thread(client, csrf_token)

        created = client.post(
            f"/api/threads/{thread_id}/runs",
            json=_run_body(),
            headers={"X-CSRF-Token": csrf_token},
        )
        assert created.status_code == 200, created.text
        run_id = created.json()["run_id"]
        assert controller.started.wait(5), "fake agent never started"

        cancelled = client.post(
            f"/api/threads/{thread_id}/runs/{run_id}/cancel?wait=true&action=interrupt",
            headers={"X-CSRF-Token": csrf_token},
        )
        assert cancelled.status_code == 204, cancelled.text
        assert controller.cancelled.wait(5), "fake agent task was not cancelled"

        run = _wait_for_status(client, thread_id, run_id, "interrupted")
        assert run["status"] == "interrupted"

        thread = client.get(f"/api/threads/{thread_id}")
        assert thread.status_code == 200, thread.text
        assert thread.json()["status"] == "idle"


def test_cancel_interrupt_generates_missing_title_from_checkpoint(isolated_app_with_title):
    """Interrupted first-turn runs should still persist an automatic thread title."""
    from starlette.testclient import TestClient

    controller = _RunController()
    factory = _make_agent_factory(
        controller,
        title="",
        answer="This run should be interrupted before a title is written.",
        block_after_first_chunk=True,
        write_title=False,
    )

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        TestClient(isolated_app_with_title) as client,
    ):
        csrf_token = _register_user(client, email="interrupt-title-e2e@example.com")
        thread_id = _create_thread(client, csrf_token)

        created = client.post(
            f"/api/threads/{thread_id}/runs",
            json=_run_body(),
            headers={"X-CSRF-Token": csrf_token},
        )
        assert created.status_code == 200, created.text
        run_id = created.json()["run_id"]
        assert controller.checkpoint_written.wait(5), "fake agent never wrote checkpoint"

        cancelled = client.post(
            f"/api/threads/{thread_id}/runs/{run_id}/cancel?wait=true&action=interrupt",
            headers={"X-CSRF-Token": csrf_token},
        )
        assert cancelled.status_code == 204, cancelled.text

        thread = client.get(f"/api/threads/{thread_id}")
        assert thread.status_code == 200, thread.text
        assert thread.json()["values"]["title"] == "Run lifecycle E2E prompt"

        search = client.post("/api/threads/search", json={"limit": 20}, headers={"X-CSRF-Token": csrf_token})
        assert search.status_code == 200, search.text
        matching = [item for item in search.json() if item["thread_id"] == thread_id]
        assert matching[0]["values"]["title"] == "Run lifecycle E2E prompt"


def test_cancel_wait_false_generates_title_from_graph_input_before_checkpoint(isolated_app_with_title):
    """Fire-and-forget cancel should title early interruptions before checkpoint."""
    from starlette.testclient import TestClient

    controller = _RunController()
    factory = _make_agent_factory(
        controller,
        title="",
        answer="This answer should never be checkpointed.",
        block_before_checkpoint=True,
        write_title=False,
    )

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        TestClient(isolated_app_with_title) as client,
    ):
        csrf_token = _register_user(client, email="interrupt-title-early-e2e@example.com")
        thread_id = _create_thread(client, csrf_token)

        created = client.post(
            f"/api/threads/{thread_id}/runs",
            json=_run_body(),
            headers={"X-CSRF-Token": csrf_token},
        )
        assert created.status_code == 200, created.text
        run_id = created.json()["run_id"]
        assert controller.started.wait(5), "fake agent never started"
        assert not controller.checkpoint_written.is_set()

        cancelled = client.post(
            f"/api/threads/{thread_id}/runs/{run_id}/cancel?wait=false&action=interrupt",
            headers={"X-CSRF-Token": csrf_token},
        )
        assert cancelled.status_code == 202, cancelled.text
        assert controller.cancelled.wait(5), "fake agent task was not cancelled"
        assert not controller.checkpoint_written.is_set()

        run = _wait_for_status(client, thread_id, run_id, "interrupted")
        assert run["status"] == "interrupted"

        thread = _wait_for_thread_title(client, thread_id, "Run lifecycle E2E prompt")
        assert thread["values"]["title"] == "Run lifecycle E2E prompt"

        matching = _wait_for_search_title(client, csrf_token, thread_id, "Run lifecycle E2E prompt")
        assert matching["values"]["title"] == "Run lifecycle E2E prompt"


@pytest.mark.anyio
async def test_sse_consumer_disconnect_cancels_inflight_run():
    """A disconnected SSE request should cancel an in-flight run when configured."""
    from app.gateway.services import sse_consumer
    from deerflow.runtime import DisconnectMode, MemoryStreamBridge, RunManager, RunStatus

    bridge = MemoryStreamBridge()
    run_manager = RunManager()
    record = await run_manager.create("thread-disconnect", on_disconnect=DisconnectMode.cancel)
    await run_manager.set_status(record.run_id, RunStatus.running)
    await bridge.publish(record.run_id, "metadata", {"run_id": record.run_id, "thread_id": record.thread_id})
    worker_started = asyncio.Event()
    worker_cancelled = asyncio.Event()

    async def _pending_worker() -> None:
        try:
            worker_started.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            worker_cancelled.set()
            raise

    record.task = asyncio.create_task(_pending_worker())
    await asyncio.wait_for(worker_started.wait(), timeout=10)

    class _DisconnectedRequest:
        headers: dict[str, str] = {}

        async def is_disconnected(self) -> bool:
            return True

    try:
        frames = []
        async for frame in sse_consumer(bridge, record, _DisconnectedRequest(), run_manager):
            frames.append(frame)

        assert frames == []
        assert record.abort_event.is_set()
        assert record.status == RunStatus.interrupted
        await asyncio.wait_for(worker_cancelled.wait(), timeout=10)
        assert record.task.cancelled()
    finally:
        if record.task is not None and not record.task.done():
            record.task.cancel()
            with suppress(asyncio.CancelledError):
                await record.task


def test_cancel_rollback_restores_pre_run_checkpoint(isolated_app):
    """HTTP cancel?action=rollback should restore the checkpoint captured before run start."""
    from starlette.testclient import TestClient

    controller = _RunController()
    factory = _make_agent_factory(
        controller,
        title="During rollback run",
        answer="This answer should be rolled back.",
        block_after_first_chunk=True,
    )

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        TestClient(isolated_app) as client,
    ):
        csrf_token = _register_user(client, email="rollback-e2e@example.com")
        thread_id = _create_thread(client, csrf_token)

        before = client.post(
            f"/api/threads/{thread_id}/state",
            json={
                "values": {
                    "title": "Before rollback",
                    "messages": [{"type": "human", "content": "before"}],
                },
                "as_node": "test_seed",
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        assert before.status_code == 200, before.text
        assert before.json()["values"]["title"] == "Before rollback"

        created = client.post(
            f"/api/threads/{thread_id}/runs",
            json=_run_body(),
            headers={"X-CSRF-Token": csrf_token},
        )
        assert created.status_code == 200, created.text
        run_id = created.json()["run_id"]
        assert controller.checkpoint_written.wait(5), "fake agent did not write in-run checkpoint"

        during = client.get(f"/api/threads/{thread_id}/state")
        assert during.status_code == 200, during.text
        assert during.json()["values"]["title"] == "During rollback run"

        rolled_back = client.post(
            f"/api/threads/{thread_id}/runs/{run_id}/cancel?wait=true&action=rollback",
            headers={"X-CSRF-Token": csrf_token},
        )
        assert rolled_back.status_code == 204, rolled_back.text
        assert controller.cancelled.wait(5), "rollback did not cancel the worker task"

        run = _wait_for_status(client, thread_id, run_id, "error")
        assert run["status"] == "error"

        after = client.get(f"/api/threads/{thread_id}/state")
        assert after.status_code == 200, after.text
        assert after.json()["values"]["title"] == "Before rollback"
        # Admission canonicalizes messages; rollback must restore that exact
        # checkpoint, including normalized message metadata.
        assert after.json()["values"]["messages"] == before.json()["values"]["messages"]


# ---------------------------------------------------------------------------
# Client disconnects through the real middleware stack
# ---------------------------------------------------------------------------
#
# TestClient and httpx.ASGITransport cannot drop a connection mid-request, so
# these tests serve the real ``create_app()`` (lifespan, AuthMiddleware,
# CSRFMiddleware) with uvicorn on a socket. A client read timeout closes the
# socket, and uvicorn reports ``http.disconnect`` exactly as it would for a
# browser, SDK or proxy that gave up.


# Bounds a regression that would otherwise hang; no assertion depends on speed.
_LIVE_DEADLINE = 30.0


@contextmanager
def _live_gateway(app, *, controller: _RunController):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on", timeout_graceful_shutdown=5))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + _LIVE_DEADLINE
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "uvicorn test server did not start"
            time.sleep(0.05)
        base_url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        with httpx.Client(base_url=base_url, headers={"Origin": base_url}, timeout=10.0) as client:
            yield client
    finally:
        controller.release.set()
        server.should_exit = True
        thread.join(_LIVE_DEADLINE)
        assert not thread.is_alive(), "uvicorn test server did not stop"


@contextmanager
def _abandoned_post(client: httpx.Client, path: str, body: dict[str, Any], headers: dict[str, str]):
    """Send a POST on its own socket and close it unanswered when the block exits.

    The block receives a callable that closes the socket earlier. Unlike a
    read timeout, the caller decides when the client gives up.
    """
    payload = json.dumps(body).encode()
    cookies = "; ".join(f"{name}={value}" for name, value in client.cookies.items())
    head = [
        f"POST {path} HTTP/1.1",
        f"Host: {client.base_url.host}:{client.base_url.port}",
        f"Origin: {client.headers['Origin']}",
        f"Cookie: {cookies}",
        "Content-Type: application/json",
        f"Content-Length: {len(payload)}",
        *(f"{name}: {value}" for name, value in headers.items()),
    ]
    sock = socket.create_connection((client.base_url.host, client.base_url.port), timeout=_LIVE_DEADLINE)
    try:
        sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode() + payload)
        yield sock.close
    finally:
        sock.close()


@contextmanager
def _connected_post(client: httpx.Client, path: str, body: dict[str, Any], headers: dict[str, str], *, release: threading.Event):
    """POST from another thread and stay connected; the block receives the response getter.

    The request has no client timeout, so it cannot drop and apply its own
    on_disconnect while the test still expects it connected. On exit, even
    after a failed assertion, *release* unblocks the fake agent and the
    posting thread must have returned.
    """
    responses: queue.Queue[httpx.Response | BaseException] = queue.Queue()

    def post() -> None:
        try:
            responses.put(client.post(path, json=body, headers=headers, timeout=None))
        except BaseException as exc:  # pragma: no cover - reported in the main test thread
            responses.put(exc)

    def response() -> httpx.Response:
        result = responses.get(timeout=_LIVE_DEADLINE)
        assert isinstance(result, httpx.Response), result
        return result

    thread = threading.Thread(target=post, name="connected-post", daemon=True)
    thread.start()
    try:
        yield response
    finally:
        release.set()
        thread.join(_LIVE_DEADLINE)
        assert not thread.is_alive(), f"POST {path} never returned"


class _HandlerRecorder:
    """Cross-thread record of a Gateway helper's calls: arguments on entry, result on exit."""

    def __init__(self) -> None:
        self.results: list[Any] = []
        self._entered: queue.Queue[dict[str, Any]] = queue.Queue()
        self._returned: queue.Queue[Any] = queue.Queue()

    def entered(self, kwargs: dict[str, Any]) -> None:
        self._entered.put(kwargs)

    def returned(self, result: Any) -> None:
        self.results.append(result)
        self._returned.put(result)

    def next_entry(self) -> dict[str, Any]:
        return self._entered.get(timeout=_LIVE_DEADLINE)

    def next_outcome(self) -> Any:
        return self._returned.get(timeout=_LIVE_DEADLINE)


@contextmanager
def _recorded_waits():
    """Record each ``/wait`` handler's completion wait; an exception is recorded as itself."""
    from app.gateway import services
    from app.gateway.routers import runs as runs_router
    from app.gateway.routers import thread_runs

    recorder = _HandlerRecorder()
    wait_for_run_completion = services.wait_for_run_completion

    async def recording(*args, **kwargs):
        recorder.entered(kwargs)
        try:
            completed = await wait_for_run_completion(*args, **kwargs)
        except BaseException as exc:
            recorder.returned(exc)
            raise
        recorder.returned(completed)
        return completed

    with patch.object(thread_runs, "wait_for_run_completion", recording), patch.object(runs_router, "wait_for_run_completion", recording):
        yield recorder


@contextmanager
def _recorded_streams():
    """Record each ``/runs/stream`` handler's consumer; its result is recorded once it has closed."""
    from app.gateway import services
    from app.gateway.routers import runs as runs_router
    from app.gateway.routers import thread_runs

    recorder = _HandlerRecorder()
    sse_consumer = services.sse_consumer

    async def recording(*args, **kwargs):
        recorder.entered(kwargs)
        consumer = sse_consumer(*args, **kwargs)
        try:
            async for frame in consumer:
                yield frame
        finally:
            # Close the real consumer here, so its on_disconnect cleanup has
            # finished before the test reads the outcome.
            await consumer.aclose()
            recorder.returned(None)

    with patch.object(thread_runs, "sse_consumer", recording), patch.object(runs_router, "sse_consumer", recording):
        yield recorder


def _wait_for_idle_thread(client, thread_id: str, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while client.get(f"/api/threads/{thread_id}").json()["status"] != "idle":
        assert time.monotonic() < deadline, f"thread {thread_id} did not become idle"
        time.sleep(0.05)


def _post_backing_off_conflicts(client, path: str, body: dict[str, Any], csrf_token: str, *, timeout: float = 5.0):
    """POST like a client that retries 409 while a cancelled run finalizes.

    A cancelled run reads ``interrupted`` before its worker finishes
    finalizing, and admission still counts it until then.
    """
    deadline = time.monotonic() + timeout
    while True:
        response = client.post(path, json=body, headers={"X-CSRF-Token": csrf_token})
        if response.status_code != 409 or time.monotonic() >= deadline:
            return response
        time.sleep(0.05)


def _only_run_id(client, thread_id: str) -> str:
    runs = client.get(f"/api/threads/{thread_id}/runs")
    assert runs.status_code == 200, runs.text
    assert len(runs.json()) == 1, runs.json()
    return runs.json()[0]["run_id"]


@pytest.mark.parametrize("route", ["thread", "stateless"])
@pytest.mark.parametrize("on_disconnect", [None, "cancel", "continue"])
def test_wait_client_disconnect_applies_on_disconnect(isolated_app, route, on_disconnect):
    """/runs/wait must honour on_disconnect when the client drops the connection."""
    controller = _RunController()
    factory = _make_agent_factory(controller, title="Wait disconnect", answer="unused", block_after_first_chunk=True)

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        _recorded_waits() as waits,
        _live_gateway(isolated_app, controller=controller) as client,
    ):
        csrf_token = _register_user(client, email=f"wait-disconnect-{route}-{on_disconnect}@example.com")
        thread_id = _create_thread(client, csrf_token)
        body = _run_body(**({"on_disconnect": on_disconnect} if on_disconnect else {}))
        if route == "thread":
            path = f"/api/threads/{thread_id}/runs/wait"
        else:
            path = "/api/runs/wait"
            body["config"]["configurable"] = {"thread_id": thread_id}

        # Drop the request once its handler waits on the parked agent.
        with _abandoned_post(client, path, body, {"X-CSRF-Token": csrf_token}):
            waits.next_entry()
            assert controller.checkpoint_written.wait(_LIVE_DEADLINE), "fake agent never wrote checkpoint"
        # The handler saw the disconnect instead of waiting for the run to end.
        assert waits.next_outcome() is False
        run_id = _only_run_id(client, thread_id)

        if on_disconnect == "continue":
            # The handler has already applied its policy; the run must be untouched.
            assert _run_status(client, thread_id, run_id) == "running"
            controller.release.set()
            assert _wait_for_status(client, thread_id, run_id, "success")["status"] == "success"
            assert not controller.cancelled.is_set(), "on_disconnect=continue must keep the run going"
        else:
            # The default policy is cancel.
            assert controller.cancelled.wait(5), "client disconnect did not cancel the run"
            assert _wait_for_status(client, thread_id, run_id, "interrupted")["status"] == "interrupted"
            _wait_for_idle_thread(client, thread_id)

    assert waits.results == [False]


def test_wait_retry_after_client_disconnect_is_admitted(isolated_app):
    """A client that timed out can retry on the same thread once the cancelled run finalizes."""
    controller = _RunController()
    factory = _make_agent_factory(controller, title="Wait retry", answer="Retried answer", block_after_first_chunk=True)

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        _recorded_waits() as waits,
        _live_gateway(isolated_app, controller=controller) as client,
    ):
        csrf_token = _register_user(client, email="wait-retry-e2e@example.com")
        thread_id = _create_thread(client, csrf_token)
        path = f"/api/threads/{thread_id}/runs/wait"

        with _abandoned_post(client, path, _run_body(), {"X-CSRF-Token": csrf_token}):
            waits.next_entry()
            assert controller.checkpoint_written.wait(_LIVE_DEADLINE), "fake agent never wrote checkpoint"
        assert waits.next_outcome() is False
        first_run_id = _only_run_id(client, thread_id)
        assert controller.cancelled.wait(5), "client disconnect did not cancel the run"
        _wait_for_status(client, thread_id, first_run_id, "interrupted")

        controller.release.set()
        retried = _post_backing_off_conflicts(client, path, _run_body(), csrf_token)
        assert retried.status_code == 200, retried.text
        statuses = sorted(run["status"] for run in client.get(f"/api/threads/{thread_id}/runs").json())
        assert statuses == ["interrupted", "success"]


def test_wait_run_finishing_before_disconnect_is_not_cancelled(isolated_app):
    """A run that ends before the client leaves keeps its result."""
    controller = _RunController()
    factory = _make_agent_factory(controller, title="Wait finished", answer="Finished answer")

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        _live_gateway(isolated_app, controller=controller) as client,
    ):
        csrf_token = _register_user(client, email="wait-finished-e2e@example.com")
        thread_id = _create_thread(client, csrf_token)

        response = client.post(f"/api/threads/{thread_id}/runs/wait", json=_run_body(), headers={"X-CSRF-Token": csrf_token})
        assert response.status_code == 200, response.text
        assert response.json()["messages"][-1]["content"] == "Finished answer"
        run_id = _only_run_id(client, thread_id)

    assert not controller.cancelled.is_set()
    assert run_id


def _run_status(client, thread_id: str, run_id: str) -> str:
    response = client.get(f"/api/threads/{thread_id}/runs/{run_id}")
    assert response.status_code == 200, response.text
    return response.json()["status"]


@pytest.mark.parametrize("creator", ["background", "wait"])
def test_wait_idempotent_retry_disconnect_keeps_original_run(isolated_app, creator):
    """Only the request that created a run applies on_disconnect to it.

    A same-key ``/runs/wait`` retry on the owning worker gets the original
    run's local record. Dropping that retry must not cancel the run, whether
    its creator was a background ``POST /runs`` or a ``/runs/wait`` that is
    still connected.
    """
    controller = _RunController()
    factory = _make_agent_factory(controller, title="Idempotent wait", answer="Original answer", block_after_first_chunk=True)

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        _recorded_waits() as waits,
        _live_gateway(isolated_app, controller=controller) as client,
        ExitStack() as cleanup,
    ):
        csrf_token = _register_user(client, email=f"wait-idempotent-{creator}@example.com")
        thread_id = _create_thread(client, csrf_token)
        headers = {"X-CSRF-Token": csrf_token, "Idempotency-Key": f"wait-retry-{creator}"}
        wait_path = f"/api/threads/{thread_id}/runs/wait"

        original_response = None
        if creator == "background":
            created = client.post(f"/api/threads/{thread_id}/runs", json=_run_body(), headers=headers)
            assert created.status_code == 200, created.text
            run_id = created.json()["run_id"]
        else:
            original_response = cleanup.enter_context(_connected_post(client, wait_path, _run_body(), headers, release=controller.release))
            waits.next_entry()
            run_id = _only_run_id(client, thread_id)
        # Drop the retry once the agent is parked after its checkpoint.
        assert controller.checkpoint_written.wait(_LIVE_DEADLINE), "fake agent never wrote checkpoint"

        with _abandoned_post(client, wait_path, _run_body(), headers):
            waits.next_entry()
        assert waits.next_outcome() is False
        # The retry's cleanup has run; the original run must be untouched.
        assert _run_status(client, thread_id, run_id) == "running"
        assert _only_run_id(client, thread_id) == run_id

        controller.release.set()
        assert _wait_for_status(client, thread_id, run_id, "success", timeout=_LIVE_DEADLINE)["status"] == "success"
        assert not controller.cancelled.is_set()
        if original_response is not None:
            assert waits.next_outcome() is True
            response = original_response()
            assert response.status_code == 200, response.text
            assert response.json()["messages"][-1]["content"] == "Original answer"


def test_wait_creator_disconnect_cancels_after_a_same_key_retry_matched(isolated_app):
    """A retry that matched the run does not take on_disconnect away from its creator.

    The retry sets ``idempotency_reused`` on the shared cached record while
    the creating ``/runs/wait`` is still waiting. The creator dropping after
    that still cancels the run, and the retry, still connected, sees it end.
    """
    controller = _RunController()
    factory = _make_agent_factory(controller, title="Creator keeps policy", answer="unused", block_after_first_chunk=True)

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        _recorded_waits() as waits,
        _live_gateway(isolated_app, controller=controller) as client,
    ):
        csrf_token = _register_user(client, email="wait-creator-after-retry@example.com")
        thread_id = _create_thread(client, csrf_token)
        headers = {"X-CSRF-Token": csrf_token, "Idempotency-Key": "wait-creator-after-retry"}
        wait_path = f"/api/threads/{thread_id}/runs/wait"

        with _abandoned_post(client, wait_path, _run_body(), headers) as drop_creator:
            waits.next_entry()
            assert controller.checkpoint_written.wait(_LIVE_DEADLINE), "fake agent never wrote checkpoint"
            run_id = _only_run_id(client, thread_id)
            with _connected_post(client, wait_path, _run_body(), headers, release=controller.release) as retry_response:
                waits.next_entry()
                drop_creator()
                # The creator saw its disconnect; the retry saw the cancelled run end.
                assert sorted([waits.next_outcome(), waits.next_outcome()]) == [False, True]
                assert _wait_for_status(client, thread_id, run_id, "interrupted", timeout=_LIVE_DEADLINE)["status"] == "interrupted"
                assert controller.cancelled.wait(_LIVE_DEADLINE), "the creator's disconnect did not cancel the run"
                response = retry_response()
                assert response.status_code == 200, response.text
                assert response.json()["status"] == "interrupted"
        assert _only_run_id(client, thread_id) == run_id


@pytest.mark.parametrize("interrupt", [False, True])
def test_concurrent_thread_streams_make_independent_progress(isolated_app, interrupt):
    """Hold three agent runs open together and drain their creator streams independently."""
    slow = _RunController()
    controls: dict[str, _RunController] = {}

    def factory(*, config):
        tid = _thread_id_from_config(config)
        return _ScriptedAgent(controls[tid], title="Concurrent chat", answer=f"reply-{tid}", block_before_checkpoint=True)

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        _live_gateway(isolated_app, controller=slow) as client,
        ThreadPoolExecutor(max_workers=3) as pool,
    ):
        csrf = _register_user(client)
        headers = {"X-CSRF-Token": csrf}

        def stream(tid: str, status: str = "success") -> None:
            body = _run_body(input={"messages": [{"role": "user", "content": f"ask-{tid}"}]})
            response = client.post(f"/api/threads/{tid}/runs/stream", headers=headers, json=body, timeout=20)
            assert response.status_code == 200, response.text
            run_id = _run_id_from_response(response)
            events = _parse_sse(response.text)
            assert events[0]["data"] == {"run_id": run_id, "thread_id": tid}
            if status == "success":
                assert [event["event"] for event in events] == ["metadata", "values", "end"]
                assert events[1]["data"]["messages"][-1]["content"] == f"reply-{tid}"
            else:
                assert [event["event"] for event in events] == ["metadata", "end"]
            _wait_for_status(client, tid, run_id, status)

        first, *peers = [_create_thread(client, csrf) for _ in range(3)]
        controls[first] = slow
        controls.update({tid: _RunController() for tid in peers})
        try:
            held = pool.submit(stream, first, "interrupted" if interrupt else "success")
            others = [pool.submit(stream, tid) for tid in peers]
            for tid, control in controls.items():
                assert control.started.wait(5), f"thread {tid} never reached the agent"

            if interrupt:
                run_id = _only_run_id(client, first)
                response = client.post(f"/api/threads/{first}/runs/{run_id}/cancel?action=interrupt&wait=false", headers=headers)
                assert response.status_code == 202
                assert slow.cancelled.wait(5)

            for tid in peers:
                controls[tid].release.set()
            for future in others:
                future.result(timeout=5)
            if not interrupt:
                assert not held.done()
                slow.release.set()
            held.result(timeout=5)
        finally:
            for control in controls.values():
                control.release.set()

        fresh = _create_thread(client, csrf)
        controls[fresh] = _RunController()
        controls[fresh].release.set()
        stream(fresh)


def test_stream_disconnect_cancels_creator_but_not_join(isolated_app):
    """The streaming paths keep their policy through the middleware stack."""
    controller = _RunController()
    factory = _make_agent_factory(controller, title="Stream disconnect", answer="unused", block_after_first_chunk=True)

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        _live_gateway(isolated_app, controller=controller) as client,
    ):
        csrf_token = _register_user(client, email="stream-disconnect-e2e@example.com")
        headers = {"X-CSRF-Token": csrf_token}

        # An observer leaving a join must not cancel the run.
        joined_thread = _create_thread(client, csrf_token)
        created = client.post(f"/api/threads/{joined_thread}/runs", json=_run_body(), headers=headers)
        assert created.status_code == 200, created.text
        joined_run = created.json()["run_id"]
        assert controller.checkpoint_written.wait(5), "fake agent never wrote checkpoint"
        with client.stream("GET", f"/api/threads/{joined_thread}/runs/{joined_run}/join") as joined:
            assert joined.status_code == 200
            next(joined.iter_bytes())
        assert not controller.cancelled.wait(1.0), "a join disconnect cancelled the run"
        assert _wait_for_status(client, joined_thread, joined_run, "running")["status"] == "running"

        # The creator leaving its own stream cancels by default.
        streamed_thread = _create_thread(client, csrf_token)
        with client.stream("POST", f"/api/threads/{streamed_thread}/runs/stream", json=_run_body(), headers=headers) as streamed:
            assert streamed.status_code == 200
            next(streamed.iter_bytes())
        streamed_run = _only_run_id(client, streamed_thread)
        assert _wait_for_status(client, streamed_thread, streamed_run, "interrupted")["status"] == "interrupted"

        controller.release.set()
        assert _wait_for_status(client, joined_thread, joined_run, "success")["status"] == "success"


@pytest.mark.parametrize("creator", ["background", "stream"])
def test_stream_idempotent_retry_disconnect_keeps_original_run(isolated_app, creator):
    """Closing a same-key ``/runs/stream`` retry only stops that stream.

    The retry gets the original run's local record on the owning worker. The
    run must keep going and succeed, whether its creator was a background
    ``POST /runs`` or a ``/runs/stream`` that is still connected.
    """
    controller = _RunController()
    factory = _make_agent_factory(controller, title="Idempotent stream", answer="Original answer", block_after_first_chunk=True)

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        _recorded_streams() as streams,
        _live_gateway(isolated_app, controller=controller) as client,
        ExitStack() as cleanup,
    ):
        csrf_token = _register_user(client, email=f"stream-idempotent-{creator}@example.com")
        thread_id = _create_thread(client, csrf_token)
        headers = {"X-CSRF-Token": csrf_token, "Idempotency-Key": f"stream-retry-{creator}"}
        stream_path = f"/api/threads/{thread_id}/runs/stream"

        original = None
        if creator == "background":
            created = client.post(f"/api/threads/{thread_id}/runs", json=_run_body(), headers=headers)
            assert created.status_code == 200, created.text
            run_id = created.json()["run_id"]
        else:
            original = cleanup.enter_context(client.stream("POST", stream_path, json=_run_body(), headers=headers))
            assert original.status_code == 200, original.read()
            streams.next_entry()
            run_id = _run_id_from_response(original)
        # Drop the retry once the agent is parked after its checkpoint.
        assert controller.checkpoint_written.wait(_LIVE_DEADLINE), "fake agent never wrote checkpoint"

        with client.stream("POST", stream_path, json=_run_body(), headers=headers) as retry:
            assert retry.status_code == 200, retry.read()
            assert _run_id_from_response(retry) == run_id
            streams.next_entry()
            next(retry.iter_bytes())
        streams.next_outcome()
        # The retry's cleanup has run; the original run must be untouched.
        assert _run_status(client, thread_id, run_id) == "running"
        assert _only_run_id(client, thread_id) == run_id

        controller.release.set()
        if original is not None:
            events = _parse_sse(_drain_stream(original, timeout=_LIVE_DEADLINE))
            assert events[-1]["event"] == "end", events
        assert _wait_for_status(client, thread_id, run_id, "success", timeout=_LIVE_DEADLINE)["status"] == "success"
        assert not controller.cancelled.is_set()


def test_stream_creator_disconnect_cancels_after_a_same_key_retry_matched(isolated_app):
    """A retry that matched the run does not take on_disconnect away from its creator.

    The retry sets ``idempotency_reused`` on the shared cached record while
    the creating ``/runs/stream`` is still open. Closing the creator after
    that still cancels the run, and the retry, still connected, sees it end.
    """
    controller = _RunController()
    factory = _make_agent_factory(controller, title="Stream creator keeps policy", answer="unused", block_after_first_chunk=True)

    with (
        patch("app.gateway.services.resolve_agent_factory", return_value=factory),
        _recorded_streams() as streams,
        _live_gateway(isolated_app, controller=controller) as client,
    ):
        csrf_token = _register_user(client, email="stream-creator-after-retry@example.com")
        thread_id = _create_thread(client, csrf_token)
        headers = {"X-CSRF-Token": csrf_token, "Idempotency-Key": "stream-creator-after-retry"}
        stream_path = f"/api/threads/{thread_id}/runs/stream"

        with client.stream("POST", stream_path, json=_run_body(), headers=headers) as creator:
            assert creator.status_code == 200, creator.read()
            streams.next_entry()
            run_id = _run_id_from_response(creator)
            assert controller.checkpoint_written.wait(_LIVE_DEADLINE), "fake agent never wrote checkpoint"
            with client.stream("POST", stream_path, json=_run_body(), headers=headers) as retry:
                assert retry.status_code == 200, retry.read()
                streams.next_entry()
                creator.close()
                streams.next_outcome()
                assert controller.cancelled.wait(_LIVE_DEADLINE), "the creator's disconnect did not cancel the run"
                assert _wait_for_status(client, thread_id, run_id, "interrupted", timeout=_LIVE_DEADLINE)["status"] == "interrupted"
                events = _parse_sse(_drain_stream(retry, timeout=_LIVE_DEADLINE))
                assert events[-1]["event"] == "end", events
            streams.next_outcome()
        assert _only_run_id(client, thread_id) == run_id


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_pre_model_extension_early_end_persists_turn_in_gateway_history(isolated_app, mode):
    """Gateway E2E regression (full + delta): an opted-in extension abefore_model
    early end persists the user input and any explicit assistant reply exactly
    once in GET /api/threads/{thread_id}/messages/page and RunRecord.message_count.

    Covers:
    1) Explicit reply turn sandwiched between two normal turns (Turns 1, 2, 3),
       verifying message_count == 2, exact turn order, run attribution, and
       checkpoint/feed message ID parity.
    2) Message-less early end (Turn 4): persists user input once
       (message_count == 1) without surfacing the synthetic MIDDLEWARE_INJECTION
       fallback in /messages/page, followed by normal Turn 5.
    3) Sync-only before_model early end (Turn 6, executing off-loop via
       asyncio.to_thread) marshaling cleanly onto RunJournal's owner loop.
    """
    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents.middleware import AgentMiddleware, hook_config
    from starlette.testclient import TestClient

    from deerflow.config.app_config import get_app_config
    from deerflow.extensions.registry import ExtensionRegistry

    get_app_config().database.checkpoint_channel_mode = mode
    get_app_config().run_events.backend = "db"

    class _AsyncEarlyEndExt(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.action: str | None = None

        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            if self.action == "explicit":
                return {"jump_to": "end", "messages": [AIMessage(content="Early answer")]}
            if self.action == "messageless":
                return {"jump_to": "end"}
            return None

    class _SyncOnlyEarlyEndExt(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.active = False

        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            if self.active:
                return {"jump_to": "end", "messages": [AIMessage(content="Sync early answer")]}
            return None

    async_ext = _AsyncEarlyEndExt()
    sync_ext = _SyncOnlyEarlyEndExt()

    class _Contributor:
        def __init__(self, *placements):
            self._placements = placements

        def contribute_middlewares(self, app_store, ctx):
            return self._placements

    registry = ExtensionRegistry()
    with registry.attributed_to("early_end_async:install"):
        registry.middlewares(_Contributor(MiddlewarePlacement(middleware=async_ext, scope=AgentScope.LEAD, placement=Placement.MODEL_PHYSICAL)))
    with registry.attributed_to("early_end_sync:install"):
        registry.middlewares(_Contributor(MiddlewarePlacement(middleware=sync_ext, scope=AgentScope.LEAD, placement=Placement.TOOL_VISIBLE)))
    loaded_extensions = registry.build()

    model = FakeToolCallingModel(
        responses=[
            AIMessage(content="First answer"),
            AIMessage(content="Third answer"),
            AIMessage(content="Fifth answer"),
        ]
    )
    with patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model), TestClient(isolated_app) as client:
        isolated_app.state.extensions = loaded_extensions
        token = _register_user(client, email=f"early-end-{mode}@example.com")
        headers = {"X-CSRF-Token": token}
        thread_id = _create_thread(client, token)
        root = f"/api/threads/{thread_id}"
        base_body = _run_body(context={"thinking_enabled": False, "is_plan_mode": False, "subagent_enabled": False})

        def _run_turn(prompt_text: str) -> str:
            resp = client.post(
                f"{root}/runs/stream",
                json={**base_body, "input": {"messages": [{"role": "user", "content": prompt_text}]}},
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            events = _parse_sse(resp.text)
            assert not any(ev["event"] == "error" for ev in events), resp.text
            assert events[-1]["event"] == "end", events
            run_id = _run_id_from_response(resp)
            _wait_for_status(client, thread_id, run_id, "success", timeout=10.0)
            return run_id

        # Turn 1: normal
        run1 = _run_turn("First question")
        # Turn 2: opted-in abefore_model early end with explicit AIMessage
        async_ext.action = "explicit"
        run2 = _run_turn("Second question")
        async_ext.action = None
        # Turn 3: normal
        run3 = _run_turn("Third question")

        run2_record = client.get(f"{root}/runs/{run2}").raise_for_status().json()
        assert run2_record["status"] == "success"
        assert run2_record["message_count"] == 2

        page_3turns = client.get(f"{root}/messages/page").raise_for_status().json()["data"]
        assert [(row["event_type"], row["content"]["content"]) for row in page_3turns] == [
            ("llm.human.input", "First question"),
            ("llm.ai.response", "First answer"),
            ("llm.human.input", "Second question"),
            ("llm.ai.response", "Early answer"),
            ("llm.human.input", "Third question"),
            ("llm.ai.response", "Third answer"),
        ]
        assert [row["run_id"] for row in page_3turns] == [run1, run1, run2, run2, run3, run3]

        # Checkpoint and event feed share the exact message ID for the explicit early reply,
        # no <system-reminder> leaks into the restored user prompt, and turn_duration is stamped.
        state_messages = client.get(f"{root}/state").raise_for_status().json()["values"]["messages"]
        checkpoint_early_ai = [m for m in state_messages if m.get("type") == "ai" and m.get("content") == "Early answer"]
        assert len(checkpoint_early_ai) == 1
        assert checkpoint_early_ai[0]["id"] == page_3turns[3]["content"]["id"]
        assert "<system-reminder>" not in page_3turns[2]["content"]["content"]
        assert "turn_duration" in (page_3turns[3]["content"].get("additional_kwargs") or {})

        # Turn 4: message-less early end -> persists user input once, no fake assistant row in /messages/page
        async_ext.action = "messageless"
        run4 = _run_turn("Fourth question")
        async_ext.action = None
        run4_record = client.get(f"{root}/runs/{run4}").raise_for_status().json()
        assert run4_record["status"] == "success"
        assert run4_record["message_count"] == 1

        # Turn 5: normal turn after message-less early end
        run5 = _run_turn("Fifth question")

        # Turn 6: sync-only before_model early end (runs via asyncio.to_thread)
        sync_ext.active = True
        run6 = _run_turn("Sixth question")
        sync_ext.active = False
        run6_record = client.get(f"{root}/runs/{run6}").raise_for_status().json()
        assert run6_record["status"] == "success"
        assert run6_record["message_count"] == 2

        # Turn 7: static breakpoint pause before before_model -> input=None resume -> early end
        # Must NOT duplicate the paused user prompt on the resumed run.
        paused_resp = client.post(
            f"{root}/runs/stream",
            json={**base_body, "input": {"messages": [{"role": "user", "content": "Seventh paused"}]}, "interrupt_before": "*"},
            headers=headers,
        )
        assert paused_resp.status_code == 200, paused_resp.text
        run7_pause = _run_id_from_response(paused_resp)
        _wait_for_status(client, thread_id, run7_pause, "success", timeout=10.0)

        async_ext.action = "explicit"
        resumed_resp = client.post(
            f"{root}/runs/stream",
            json={**base_body, "input": None},
            headers=headers,
        )
        assert resumed_resp.status_code == 200, resumed_resp.text
        run7_resume = _run_id_from_response(resumed_resp)
        _wait_for_status(client, thread_id, run7_resume, "success", timeout=10.0)
        async_ext.action = None
        assert client.get(f"{root}/runs/{run7_resume}").raise_for_status().json()["message_count"] == 1

        page_all = client.get(f"{root}/messages/page").raise_for_status().json()["data"]
        expected_rows = [
            ("llm.human.input", "First question"),
            ("llm.ai.response", "First answer"),
            ("llm.human.input", "Second question"),
            ("llm.ai.response", "Early answer"),
            ("llm.human.input", "Third question"),
            ("llm.ai.response", "Third answer"),
            ("llm.human.input", "Fourth question"),
            ("llm.human.input", "Fifth question"),
            ("llm.ai.response", "Fifth answer"),
            ("llm.human.input", "Sixth question"),
            ("llm.ai.response", "Sync early answer"),
            ("llm.human.input", "Seventh paused"),
            ("llm.ai.response", "Early answer"),
        ]
        assert [(row["event_type"], row["content"]["content"]) for row in page_all] == expected_rows
        assert [row["run_id"] for row in page_all] == [run1, run1, run2, run2, run3, run3, run4, run5, run5, run6, run6, run7_pause, run7_resume]

        # Backward pagination across the early-ended turn boundary preserves exact order.
        p_latest = client.get(f"{root}/messages/page?limit=5").raise_for_status().json()
        assert p_latest["has_more"] is True
        p_older = client.get(f"{root}/messages/page?limit=10&before_seq={p_latest['next_before_seq']}").raise_for_status().json()
        assert [(row["event_type"], row["content"]["content"]) for row in (p_older["data"] + p_latest["data"])] == expected_rows


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("value", ["ok", "art_12345678"], ids=["executed", "unknown-handle"])
def test_pre_model_extension_early_end_after_tool_call_persists_explicit_reply_once(isolated_app, mode, value):
    """Both executed and middleware-supplied tool results precede the early
    reply in history, even when Overwrite replays the full message list."""
    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents.middleware import AgentMiddleware, hook_config
    from langchain_core.tools import tool
    from langgraph.types import Overwrite
    from starlette.testclient import TestClient

    from deerflow.config.app_config import get_app_config
    from deerflow.extensions.registry import ExtensionRegistry

    get_app_config().database.checkpoint_channel_mode = mode
    get_app_config().run_events.backend = "db"

    @tool
    def gateway_probe_tool(value: str) -> str:
        """Return a probe value."""
        return f"probe:{value}"

    class _PostToolEarlyEndExt(AgentMiddleware):
        tools = [gateway_probe_tool]

        def __init__(self) -> None:
            super().__init__()
            self.before_model_calls = 0

        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            self.before_model_calls += 1
            if self.before_model_calls == 2:
                return {
                    "jump_to": "end",
                    "messages": Overwrite([*state["messages"], {"role": "assistant", "content": "Post-tool early answer"}]),
                }
            return None

    class _Contributor:
        def __init__(self, placement):
            self._placement = placement

        def contribute_middlewares(self, app_store, ctx):
            return (self._placement,)

    ext = _PostToolEarlyEndExt()
    registry = ExtensionRegistry()
    with registry.attributed_to("post_tool_early_end:install"):
        registry.middlewares(_Contributor(MiddlewarePlacement(middleware=ext, scope=AgentScope.LEAD, placement=Placement.STANDARD)))
    loaded_extensions = registry.build()

    model = FakeToolCallingModel(
        responses=[
            AIMessage(
                content="Calling probe tool",
                tool_calls=[{"name": "gateway_probe_tool", "args": {"value": value}, "id": "call_gw_probe_1", "type": "tool_call"}],
            ),
            AIMessage(content="Should not run after early end"),
        ]
    )
    with patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model), TestClient(isolated_app) as client:
        isolated_app.state.extensions = loaded_extensions
        token = _register_user(client, email=f"post-tool-early-{mode}@example.com")
        headers = {"X-CSRF-Token": token}
        thread_id = _create_thread(client, token)
        root = f"/api/threads/{thread_id}"
        base_body = _run_body(context={"thinking_enabled": False, "is_plan_mode": False, "subagent_enabled": False})

        resp = client.post(
            f"{root}/runs/stream",
            json={**base_body, "input": {"messages": [{"role": "user", "content": "Run probe then stop"}]}},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        events = _parse_sse(resp.text)
        assert not any(ev["event"] == "error" for ev in events), resp.text
        assert events[-1]["event"] == "end", events
        run_id = _run_id_from_response(resp)
        run_record = _wait_for_status(client, thread_id, run_id, "success", timeout=10.0)
        assert run_record["status"] == "success"

        page = client.get(f"{root}/messages/page").raise_for_status().json()["data"]
        human_rows = [row for row in page if row["event_type"] == "llm.human.input"]
        ai_rows = [row for row in page if row["event_type"] == "llm.ai.response"]
        tool_rows = [row for row in page if row["event_type"] == "llm.tool.result"]
        assert [row["content"]["content"] for row in human_rows] == ["Run probe then stop"]
        # An unknown handle produces a ToolMessage without an on_tool_end callback.
        # It still belongs before the early reply, just like an executed tool result.
        assert [row["event_type"] for row in page] == ["llm.human.input", "llm.ai.response", "llm.tool.result", "llm.ai.response"]
        if value == "ok":
            assert tool_rows[0]["content"]["content"] == "probe:ok"
        else:
            assert tool_rows[0]["content"]["status"] == "error"
        assert [row["content"]["content"] for row in ai_rows] == ["Calling probe tool", "Post-tool early answer"]
        assert run_record["message_count"] == 4


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_pre_model_extension_early_end_persists_admitted_steer_and_hides_extension_inputs(isolated_app, mode):
    """Gateway E2E regression (full + delta): when RunInputAdmissionMiddleware
    admits a user Steer update (and a hidden extension input) before an opted-in
    extension stops in abefore_model, the original prompt, visible Steer update,
    and explicit assistant reply are persisted in order, exactly once, with
    message_count == 3 and without exposing the hidden extension input."""
    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents.middleware import AgentMiddleware, hook_config
    from starlette.testclient import TestClient

    from deerflow.config.app_config import get_app_config
    from deerflow.extensions.registry import ExtensionRegistry
    from deerflow.runtime.runs.inputs import INPUT_CONTEXT_KEY

    get_app_config().database.checkpoint_channel_mode = mode
    get_app_config().run_events.backend = "db"

    class _SteerEarlyEndExt(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.active = False

        async def abefore_agent(self, state, runtime):
            if not self.active:
                return None
            control = runtime.context.get(INPUT_CONTEXT_KEY) if isinstance(getattr(runtime, "context", None), dict) else None
            assert control is not None, "Expected Gateway RunInputControl in runtime.context"
            await control.inputs.submit("steer-user-1", "Steer update", "steer", source="user")
            await control.inputs.submit("steer-ext-1", "Hidden extension input", "steer", source="extension")
            return None

        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            if self.active:
                return {"jump_to": "end", "messages": [AIMessage(content="Early steered answer")]}
            return None

    class _Contributor:
        def __init__(self, placement):
            self._placement = placement

        def contribute_middlewares(self, app_store, ctx):
            return (self._placement,)

    ext = _SteerEarlyEndExt()
    registry = ExtensionRegistry()
    with registry.attributed_to("steer_early_end:install"):
        registry.middlewares(_Contributor(MiddlewarePlacement(middleware=ext, scope=AgentScope.LEAD, placement=Placement.MODEL_PHYSICAL)))
    loaded_extensions = registry.build()

    model = FakeToolCallingModel(responses=[AIMessage(content="Follow-up answer")])
    with patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model), TestClient(isolated_app) as client:
        isolated_app.state.extensions = loaded_extensions
        token = _register_user(client, email=f"steer-early-{mode}@example.com")
        headers = {"X-CSRF-Token": token}
        thread_id = _create_thread(client, token)
        root = f"/api/threads/{thread_id}"
        base_body = _run_body(context={"thinking_enabled": False, "is_plan_mode": False, "subagent_enabled": False})

        # Turn 1: original input + admitted user Steer + hidden extension Steer -> pre-model early end
        ext.active = True
        r1 = client.post(
            f"{root}/runs/stream",
            json={**base_body, "input": {"messages": [{"role": "user", "content": "Original request"}]}},
            headers=headers,
        )
        assert r1.status_code == 200, r1.text
        ev1 = _parse_sse(r1.text)
        assert not any(ev["event"] == "error" for ev in ev1), r1.text
        assert ev1[-1]["event"] == "end", ev1
        run1 = _run_id_from_response(r1)
        run1_record = _wait_for_status(client, thread_id, run1, "success", timeout=10.0)
        ext.active = False

        assert run1_record["message_count"] == 3
        page1 = client.get(f"{root}/messages/page").raise_for_status().json()["data"]
        assert [(row["event_type"], row["content"]["content"]) for row in page1] == [
            ("llm.human.input", "Original request"),
            ("llm.human.input", "Steer update"),
            ("llm.ai.response", "Early steered answer"),
        ]
        assert [row["run_id"] for row in page1] == [run1, run1, run1]
        assert all("Hidden extension input" not in str(row["content"]) for row in page1)
        assert all("<system-reminder>" not in str(row["content"]["content"]) for row in page1)

        # Turn 2: subsequent normal turn must NOT duplicate Turn 1's Steer update
        r2 = client.post(
            f"{root}/runs/stream",
            json={**base_body, "input": {"messages": [{"role": "user", "content": "Follow-up question"}]}},
            headers=headers,
        )
        assert r2.status_code == 200, r2.text
        ev2 = _parse_sse(r2.text)
        assert not any(ev["event"] == "error" for ev in ev2), r2.text
        run2 = _run_id_from_response(r2)
        run2_record = _wait_for_status(client, thread_id, run2, "success", timeout=10.0)
        assert run2_record["message_count"] == 2

        page2 = client.get(f"{root}/messages/page").raise_for_status().json()["data"]
        assert [(row["event_type"], row["content"]["content"]) for row in page2] == [
            ("llm.human.input", "Original request"),
            ("llm.human.input", "Steer update"),
            ("llm.ai.response", "Early steered answer"),
            ("llm.human.input", "Follow-up question"),
            ("llm.ai.response", "Follow-up answer"),
        ]
        assert [row["run_id"] for row in page2] == [run1, run1, run1, run2, run2]
