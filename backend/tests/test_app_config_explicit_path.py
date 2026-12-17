"""Explicit ``reload_app_config(config_path)`` must pin that file for later reads.

Mirrors the ``_extensions_config_source`` contract: once an explicit path is
reloaded, ``get_app_config()`` (and therefore ``DeerFlowClient(config_path=...)``)
must keep following that file instead of ambient default resolution.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import yaml
from langchain.agents import create_agent
from langgraph.checkpoint.memory import InMemorySaver

import deerflow.config.app_config as app_config_module
from deerflow.client import DeerFlowClient
from deerflow.config.agents_api_config import load_agents_api_config_from_dict
from deerflow.config.app_config import (
    AppConfig,
    get_app_config,
    reload_app_config,
    reset_app_config,
    set_app_config,
)
from deerflow.config.checkpointer_config import load_checkpointer_config_from_dict
from deerflow.config.extensions_config import reset_extensions_config
from deerflow.config.guardrails_config import load_guardrails_config_from_dict
from deerflow.config.memory_config import load_memory_config_from_dict
from deerflow.config.paths import Paths
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.stream_bridge_config import load_stream_bridge_config_from_dict
from deerflow.config.subagents_config import load_subagents_config_from_dict
from deerflow.config.summarization_config import load_summarization_config_from_dict
from deerflow.config.title_config import get_title_config, load_title_config_from_dict
from deerflow.config.tool_search_config import load_tool_search_config_from_dict
from deerflow.runtime.checkpointer import reset_checkpointer
from deerflow.runtime.store import reset_store
from deerflow.sandbox.sandbox_provider import (
    SandboxConfigBindingError,
    get_bound_sandbox_config,
    get_sandbox_provider,
    reset_sandbox_provider,
)
from deerflow.storage import reset_blob_store


def _reset_singletons() -> None:
    reset_extensions_config()
    load_title_config_from_dict({})
    load_summarization_config_from_dict({})
    load_memory_config_from_dict({})
    load_agents_api_config_from_dict({})
    load_subagents_config_from_dict({})
    load_tool_search_config_from_dict({})
    load_guardrails_config_from_dict({})
    load_checkpointer_config_from_dict(None)
    load_stream_bridge_config_from_dict(None)
    reset_checkpointer()
    reset_store()
    reset_blob_store()
    reset_app_config()


def _write_config(path: Path, *, model_name: str, model: str = "gpt-test", supports_vision: bool = False, **sections) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "models": [
                    {
                        "name": model_name,
                        "use": "langchain_openai:ChatOpenAI",
                        "model": model,
                        "supports_vision": supports_vision,
                    }
                ],
                **sections,
            }
        ),
        encoding="utf-8",
    )


def _model_names(config: AppConfig) -> list[str]:
    return [model.name for model in config.models]


@pytest.fixture
def isolated_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point ambient resolution at an empty tmp project root (no config.yaml)."""
    monkeypatch.delenv("DEER_FLOW_CONFIG_PATH", raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    # Avoid legacy monorepo candidates finding the checkout's config.yaml.
    monkeypatch.setattr(
        app_config_module,
        "_legacy_config_candidates",
        lambda: (),
    )
    _reset_singletons()
    yield tmp_path
    _reset_singletons()


def test_get_app_config_follows_explicit_reload_without_ambient(isolated_project: Path) -> None:
    custom = isolated_project / "custom" / "config.yaml"
    custom.parent.mkdir()
    _write_config(custom, model_name="custom-model")

    reload_app_config(str(custom))
    cfg = get_app_config()
    assert _model_names(cfg) == ["custom-model"]


def test_client_config_path_overrides_sibling_default(isolated_project: Path) -> None:
    _write_config(isolated_project / "config.yaml", model_name="default-model")
    custom = isolated_project / "custom.yaml"
    _write_config(custom, model_name="custom-model")

    client = DeerFlowClient(config_path=str(custom))
    assert _model_names(client._app_config) == ["custom-model"]
    assert _model_names(get_app_config()) == ["custom-model"]


def test_client_config_path_works_with_no_default_config(isolated_project: Path) -> None:
    custom = isolated_project / "only-custom.yaml"
    _write_config(custom, model_name="custom-model")

    client = DeerFlowClient(config_path=str(custom))
    assert _model_names(client._app_config) == ["custom-model"]
    assert _model_names(get_app_config()) == ["custom-model"]


@pytest.fixture
def client_config_path(isolated_project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("deerflow.config.paths._paths", Paths(isolated_project))
    monkeypatch.setenv("DEER_FLOW_SKILLS_PATH", str(isolated_project / "skills"))
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    extensions = isolated_project / "extensions_config.json"
    extensions.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions))
    return isolated_project / "config.yaml"


def test_client_keeps_model_and_vision_tool_together_after_reload(client_config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requests = []

    def respond(self, request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        chunk = {"id": "chatcmpl-vision", "choices": [{"index": 0, "delta": {"content": "Done"}, "finish_reason": "stop"}]}
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    settings = {"memory": {"enabled": False}, "title": {"enabled": False}}
    _write_config(client_config_path, model_name="offline", model="vision", supports_vision=True, **settings)
    client = DeerFlowClient(config_path=str(client_config_path), checkpointer=InMemorySaver())
    _write_config(client_config_path, model_name="offline", model="text-only", **settings)
    assert get_app_config().models[0].model == "text-only"

    client.chat("Hello", thread_id="first")
    client.reset_agent()
    client.chat("Hello", thread_id="reset")
    assert [request["model"] for request in requests] == ["vision", "vision"]
    for request in requests:
        assert "view_image" in {tool["function"]["name"] for tool in request["tools"]}


@pytest.mark.parametrize(("initial", "replacement"), [("alpha", None), (None, "beta"), ("alpha", "beta")])
def test_client_acp_tool_and_prompt_use_the_same_snapshot(client_config_path: Path, initial: str | None, replacement: str | None) -> None:
    def write_agents(name: str | None) -> None:
        agents = {name: {"command": "unused", "description": "Offline agent"}} if name else {}
        _write_config(client_config_path, model_name="offline", acp_agents=agents)

    write_agents(initial)
    client = DeerFlowClient(config_path=str(client_config_path), checkpointer=InMemorySaver())
    # Force a real reload before the client builds its graph for the first time.
    write_agents(replacement)
    assert list(get_app_config().acp_agents) == ([replacement] if replacement else [])
    with patch("deerflow.client.create_agent", wraps=create_agent) as assemble:
        client._ensure_agent(client._get_runnable_config("acp"))

    args = assemble.call_args.kwargs
    tool = next((tool for tool in args["tools"] if tool.name == "invoke_acp_agent"), None)
    assert ("invoke_acp_agent" in args["system_prompt"]) == bool(initial)
    if initial is None:
        assert tool is None
    else:
        assert tool is not None
        assert initial in tool.description


def test_explicit_pin_revalidates_edits_and_clears_on_reset(isolated_project: Path) -> None:
    custom = isolated_project / "pinned.yaml"
    _write_config(custom, model_name="first-model")
    reload_app_config(str(custom))
    assert _model_names(get_app_config()) == ["first-model"]

    _write_config(custom, model_name="edited-model")
    assert _model_names(get_app_config()) == ["edited-model"]

    other = isolated_project / "other.yaml"
    _write_config(other, model_name="other-model")
    reload_app_config(str(other))
    assert _model_names(get_app_config()) == ["other-model"]
    assert app_config_module._app_config_source == str(other)

    # Failed reload keeps the prior pin.
    missing = isolated_project / "missing.yaml"
    with pytest.raises(FileNotFoundError):
        reload_app_config(str(missing))
    assert app_config_module._app_config_source == str(other)
    assert _model_names(get_app_config()) == ["other-model"]

    # Argument-less reload clears the pin (and fails here: no ambient file).
    with pytest.raises(FileNotFoundError):
        reload_app_config()
    assert app_config_module._app_config_source is None

    # Re-pin, then reset clears.
    reload_app_config(str(custom))
    assert app_config_module._app_config_source == str(custom)
    reset_app_config()
    assert app_config_module._app_config_source is None

    # set_app_config clears the pin.
    reload_app_config(str(custom))
    injected = AppConfig.from_file(str(custom))
    set_app_config(injected)
    assert app_config_module._app_config_source is None
    assert get_app_config() is injected


@pytest.mark.parametrize("entrypoint", ["reload", "client"])
@pytest.mark.parametrize("has_decoy", [False, True])
def test_relative_explicit_pin_survives_working_directory_changes(isolated_project: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str, has_decoy: bool) -> None:
    custom = isolated_project / "custom" / "config.yaml"
    custom.parent.mkdir()
    _write_config(custom, model_name="original-model")
    elsewhere = isolated_project / "elsewhere"
    elsewhere.mkdir()
    if has_decoy:
        decoy = elsewhere / "custom" / "config.yaml"
        decoy.parent.mkdir()
        _write_config(decoy, model_name="decoy-model")
    monkeypatch.chdir(isolated_project)
    if entrypoint == "client":
        DeerFlowClient(config_path="custom/config.yaml")
    else:
        reload_app_config("custom/config.yaml")

    monkeypatch.chdir(elsewhere)

    assert _model_names(get_app_config()) == ["original-model"]
    assert app_config_module._app_config_source == str(custom)
    _write_config(custom, model_name="edited-model")
    assert _model_names(get_app_config()) == ["edited-model"]


@pytest.mark.parametrize("operation", ["get", "explicit-reload", "ambient-reload", "reset", "set"])
def test_explicit_reload_publishes_cache_and_pin_atomically(isolated_project: Path, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    ambient = isolated_project / "config.yaml"
    first = isolated_project / "first.yaml"
    second = isolated_project / "second.yaml"
    third = isolated_project / "third.yaml"
    for path, name in [(ambient, "ambient-model"), (first, "first-model"), (second, "second-model"), (third, "third-model")]:
        _write_config(path, model_name=name)
    injected = AppConfig.from_file(str(third))
    reload_app_config(str(first))

    published = threading.Event()
    release = threading.Event()
    contender_reached = threading.Event()
    roles = threading.local()
    original_load = app_config_module._load_and_cache_app_config
    original_lock = getattr(app_config_module, "_app_config_lock", threading.RLock())

    class ObservedLock:
        def __enter__(self):
            if getattr(roles, "value", None) == "contender":
                contender_reached.set()
            return original_lock.__enter__()

        def __exit__(self, *args):
            return original_lock.__exit__(*args)

    def pause_after_cache_load(*args, **kwargs):
        loaded = original_load(*args, **kwargs)
        if getattr(roles, "value", None) == "writer":
            published.set()
            assert release.wait(10), "writer was not released"
        return loaded

    def writer():
        roles.value = "writer"
        return reload_app_config(str(second))

    def contender():
        roles.value = "contender"
        try:
            if operation == "get":
                return get_app_config()
            if operation == "explicit-reload":
                return reload_app_config(str(third))
            if operation == "ambient-reload":
                return reload_app_config()
            if operation == "reset":
                return reset_app_config()
            return set_app_config(injected)
        finally:
            # Unfixed operations complete without a critical section. Observe that
            # boundary too, so the test reproduces the race without timing sleeps.
            contender_reached.set()

    monkeypatch.setattr(app_config_module, "_load_and_cache_app_config", pause_after_cache_load)
    monkeypatch.setattr(app_config_module, "_app_config_lock", ObservedLock(), raising=False)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending_writer = pool.submit(writer)
        try:
            assert published.wait(10), "writer did not publish its cache"
            pending_contender = pool.submit(contender)
            assert contender_reached.wait(10), "contender did not reach the cache operation"
        finally:
            release.set()
        assert _model_names(pending_writer.result(timeout=10)) == ["second-model"]
        contender_result = pending_contender.result(timeout=10)

    expected_source = {"get": str(second), "explicit-reload": str(third)}.get(operation)
    assert app_config_module._app_config_source == expected_source
    if operation == "get":
        assert _model_names(contender_result) == ["second-model"]
    if operation == "set":
        assert get_app_config() is injected
    if operation == "reset":
        assert app_config_module._app_config is None
    expected_model = {
        "get": "second-model",
        "explicit-reload": "third-model",
        "ambient-reload": "ambient-model",
        "reset": "ambient-model",
        "set": "third-model",
    }[operation]
    if operation != "reset":
        assert _model_names(app_config_module._app_config) == [expected_model]
    assert _model_names(get_app_config()) == [expected_model]


def test_client_binds_sandbox_config_and_rejects_incompatible_second_client(isolated_project: Path) -> None:
    first_path = isolated_project / "first.yaml"
    second_path = isolated_project / "second.yaml"
    _write_config(first_path, model_name="first-model", sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider", "replicas": 1}, title={"enabled": True})
    _write_config(second_path, model_name="second-model", sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider", "replicas": 2}, title={"enabled": False})

    try:
        first = DeerFlowClient(config_path=str(first_path))
        bound = get_bound_sandbox_config()
        assert isinstance(bound, SandboxConfig)
        assert bound.replicas == 1
        first_config = first._app_config

        with pytest.raises(SandboxConfigBindingError, match="already bound"):
            DeerFlowClient(config_path=str(second_path))

        assert get_bound_sandbox_config() == bound
        assert first._app_config is first_config
        assert _model_names(get_app_config()) == ["first-model"]
        assert get_app_config().sandbox.replicas == 1
        assert get_title_config().enabled is True
    finally:
        reset_sandbox_provider()


def test_client_rejects_incompatible_config_after_provider_lookup(isolated_project: Path) -> None:
    first_path = isolated_project / "first.yaml"
    second_path = isolated_project / "second.yaml"
    _write_config(first_path, model_name="first-model", sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider", "replicas": 1})
    _write_config(second_path, model_name="second-model", sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider", "replicas": 2})

    try:
        DeerFlowClient(config_path=str(first_path))
        provider = get_sandbox_provider()

        with pytest.raises(SandboxConfigBindingError, match="already bound"):
            DeerFlowClient(config_path=str(second_path))

        assert get_sandbox_provider() is provider
        assert _model_names(get_app_config()) == ["first-model"]
    finally:
        reset_sandbox_provider()


def test_client_allows_new_config_when_sandbox_configuration_matches(isolated_project: Path) -> None:
    first_path = isolated_project / "first.yaml"
    second_path = isolated_project / "second.yaml"
    _write_config(first_path, model_name="first-model")
    _write_config(second_path, model_name="second-model")

    try:
        first = DeerFlowClient(config_path=str(first_path))
        second = DeerFlowClient(config_path=str(second_path))

        assert _model_names(first._app_config) == ["first-model"]
        assert _model_names(second._app_config) == ["second-model"]
        assert _model_names(get_app_config()) == ["second-model"]
    finally:
        reset_sandbox_provider()


def test_reset_sandbox_provider_clears_sandbox_config_binding(isolated_project: Path) -> None:
    first_path = isolated_project / "first.yaml"
    second_path = isolated_project / "second.yaml"
    _write_config(first_path, model_name="first-model")
    _write_config(second_path, model_name="second-model", sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider", "replicas": 2})

    try:
        DeerFlowClient(config_path=str(first_path))
        reset_sandbox_provider()
        DeerFlowClient(config_path=str(second_path))
        assert get_app_config().sandbox.replicas == 2
    finally:
        reset_sandbox_provider()
