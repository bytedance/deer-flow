"""Explicit ``reload_app_config(config_path)`` must pin that file for later reads.

Mirrors the ``_extensions_config_source`` contract: once an explicit path is
reloaded, ``get_app_config()`` (and therefore ``DeerFlowClient(config_path=...)``)
must keep following that file instead of ambient default resolution.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
from deerflow.config.stream_bridge_config import load_stream_bridge_config_from_dict
from deerflow.config.subagents_config import load_subagents_config_from_dict
from deerflow.config.summarization_config import load_summarization_config_from_dict
from deerflow.config.title_config import load_title_config_from_dict
from deerflow.config.tool_search_config import load_tool_search_config_from_dict
from deerflow.runtime.checkpointer import reset_checkpointer
from deerflow.runtime.store import reset_store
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


def _write_config(path: Path, *, model_name: str, model: str = "gpt-test", supports_vision: bool = False, sandbox: dict | None = None, **sections) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "sandbox": sandbox if sandbox is not None else {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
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
    for env_name in (
        "DEER_FLOW_CONFIG_PATH",
        "DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL",
        "DEER_FLOW_STREAM_BRIDGE_REDIS_URL",
        "REDIS_URL",
    ):
        monkeypatch.delenv(env_name, raising=False)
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


def test_client_incompatible_sandbox_before_provider_init_preserves_state(isolated_project: Path) -> None:
    from deerflow.config.memory_config import get_memory_config
    from deerflow.config.title_config import get_title_config
    from deerflow.sandbox.local import LocalSandboxProvider
    from deerflow.sandbox.sandbox_provider import (
        SandboxConfigBindingError,
        get_active_sandbox_binding,
        get_initialized_sandbox_provider,
        get_sandbox_provider,
    )

    config_a = isolated_project / "a.yaml"
    config_b = isolated_project / "b.yaml"
    _write_config(config_a, model_name="model-a", sandbox={"use": "local"}, title={"enabled": False}, memory={"enabled": False})
    _write_config(config_b, model_name="model-b", sandbox={"use": "aio"}, title={"enabled": True}, memory={"enabled": True})

    client_a = DeerFlowClient(config_path=str(config_a))
    assert get_active_sandbox_binding() is not None
    assert get_active_sandbox_binding().provider_id == "local"
    assert get_initialized_sandbox_provider() is None

    with pytest.raises(SandboxConfigBindingError, match="local"):
        DeerFlowClient(config_path=str(config_b))

    assert _model_names(client_a._app_config) == ["model-a"]
    assert _model_names(app_config_module._app_config) == ["model-a"]
    assert app_config_module._app_config_source == str(config_a)
    assert get_title_config().enabled is False
    assert get_memory_config().enabled is False
    assert get_active_sandbox_binding().provider_id == "local"
    assert isinstance(get_sandbox_provider(), LocalSandboxProvider)


def test_client_incompatible_sandbox_after_provider_init_preserves_provider_and_config(isolated_project: Path) -> None:
    from deerflow.config.title_config import get_title_config
    from deerflow.sandbox.sandbox_provider import (
        SandboxConfigBindingError,
        get_active_sandbox_binding,
        get_initialized_sandbox_provider,
        get_sandbox_provider,
    )

    config_a = isolated_project / "a.yaml"
    config_b = isolated_project / "b.yaml"
    _write_config(config_a, model_name="model-a", sandbox={"use": "local"}, title={"enabled": False})
    _write_config(config_b, model_name="model-b", sandbox={"use": "aio"}, title={"enabled": True})

    DeerFlowClient(config_path=str(config_a))
    provider_a = get_sandbox_provider()

    with pytest.raises(SandboxConfigBindingError):
        DeerFlowClient(config_path=str(config_b))

    assert get_initialized_sandbox_provider() is provider_a
    assert _model_names(app_config_module._app_config) == ["model-a"]
    assert app_config_module._app_config_source == str(config_a)
    assert get_title_config().enabled is False
    assert get_active_sandbox_binding().provider_id == "local"


def test_client_ambient_reload_incompatible_sandbox_preserves_cache_and_singletons(isolated_project: Path) -> None:
    import deerflow.config.memory_config as memory_config_module
    from deerflow.config.checkpointer_config import get_checkpointer_config
    from deerflow.config.title_config import get_title_config
    from deerflow.sandbox.sandbox_provider import SandboxConfigBindingError, get_active_sandbox_binding

    ambient = isolated_project / "config.yaml"
    _write_config(
        ambient,
        model_name="model-a",
        sandbox={"use": "local"},
        title={"enabled": False},
        memory={"enabled": False},
        checkpointer={"type": "memory"},
    )

    DeerFlowClient()
    assert get_active_sandbox_binding().provider_id == "local"

    # Edit on-disk config.yaml to incompatible sandbox B and different singletons.
    _write_config(
        ambient,
        model_name="model-b",
        sandbox={"use": "aio"},
        title={"enabled": True},
        memory={"enabled": True},
        checkpointer={"type": "sqlite", "connection_string": str(isolated_project / "b.db")},
    )

    with pytest.raises(SandboxConfigBindingError):
        DeerFlowClient()

    assert _model_names(app_config_module._app_config) == ["model-a"]
    assert get_title_config().enabled is False
    # Inspect the memory singleton directly without triggering a normal hot-reload via get_memory_config().
    assert memory_config_module._memory_config.enabled is False
    assert get_checkpointer_config().type == "memory"
    assert get_active_sandbox_binding().provider_id == "local"


def test_client_reuses_equivalent_sandbox_spelling_lazily_and_switches_after_reset(isolated_project: Path) -> None:
    from deerflow.sandbox.sandbox_provider import (
        get_active_sandbox_binding,
        get_initialized_sandbox_provider,
        reset_sandbox_provider,
    )

    config_short = isolated_project / "aio_short.yaml"
    config_full = isolated_project / "aio_full.yaml"
    config_local = isolated_project / "local.yaml"
    _write_config(config_short, model_name="model-a", sandbox={"use": "aio"})
    _write_config(config_full, model_name="model-b", sandbox={"use": "deerflow.community.aio_sandbox:AioSandboxProvider"})
    _write_config(config_local, model_name="model-c", sandbox={"use": "local"})

    DeerFlowClient(config_path=str(config_short))
    first_binding = get_active_sandbox_binding()
    assert first_binding is not None and first_binding.provider_id == "aio"
    assert get_initialized_sandbox_provider() is None

    DeerFlowClient(config_path=str(config_full))
    assert get_active_sandbox_binding() is first_binding
    assert get_initialized_sandbox_provider() is None

    reset_sandbox_provider()
    DeerFlowClient(config_path=str(config_local))
    assert get_active_sandbox_binding().provider_id == "local"


def test_client_concurrent_incompatible_configs_serialize_without_corruption(isolated_project: Path) -> None:
    from deerflow.sandbox.sandbox_provider import (
        SandboxConfigBindingError,
        get_active_sandbox_binding,
        get_initialized_sandbox_provider,
    )

    config_a = isolated_project / "a.yaml"
    config_b = isolated_project / "b.yaml"
    _write_config(config_a, model_name="model-a", sandbox={"use": "local"})
    _write_config(config_b, model_name="model-b", sandbox={"use": "aio"})

    barrier = threading.Barrier(2)

    def build(path: Path) -> tuple[str, object]:
        barrier.wait(timeout=5)
        try:
            client = DeerFlowClient(config_path=str(path))
            return "ok", client
        except SandboxConfigBindingError as exc:
            return "conflict", exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(build, config_a)
        f_b = pool.submit(build, config_b)
        res_a = f_a.result(timeout=10)
        res_b = f_b.result(timeout=10)

    outcomes = [res_a[0], res_b[0]]
    assert sorted(outcomes) == ["conflict", "ok"]
    expected_provider, expected_model, expected_source = ("local", "model-a", str(config_a)) if res_a[0] == "ok" else ("aio", "model-b", str(config_b))
    assert get_active_sandbox_binding().provider_id == expected_provider
    assert _model_names(app_config_module._app_config) == [expected_model]
    assert app_config_module._app_config_source == expected_source
    assert get_initialized_sandbox_provider() is None


def test_client_rolls_back_new_sandbox_binding_when_singleton_apply_fails(isolated_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.sandbox.sandbox_provider import get_active_sandbox_binding

    config_a = isolated_project / "a.yaml"
    _write_config(config_a, model_name="model-a", sandbox={"use": "local"})

    def fail_singletons(_cfg: AppConfig) -> None:
        raise RuntimeError("singleton boom")

    monkeypatch.setattr(AppConfig, "_apply_singleton_configs", classmethod(lambda cls, cfg: fail_singletons(cfg)))
    with pytest.raises(RuntimeError, match="singleton boom"):
        DeerFlowClient(config_path=str(config_a))

    assert get_active_sandbox_binding() is None
    assert app_config_module._app_config is None
    assert app_config_module._app_config_source is None


def _make_recording_sandbox_provider(
    *,
    created: list[object] | None = None,
    entered: threading.Event | None = None,
    release: threading.Event | None = None,
    sandbox_id: str = "id",
):
    """Build a minimal ``SandboxProvider`` test double with optional construction barrier."""
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    class _RecordingSandboxProvider(sandbox_provider_module.SandboxProvider):
        def __init__(self) -> None:
            self.shutdown_calls = 0
            if created is not None:
                created.append(self)
            if entered is not None:
                entered.set()
            if release is not None:
                assert release.wait(5.0)

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            return sandbox_id

        def get(self, sandbox_id: str):
            return None

        def release(self, sandbox_id: str) -> None:
            pass

        def shutdown(self) -> None:
            self.shutdown_calls += 1

    return _RecordingSandboxProvider


def test_client_rollback_preserves_live_provider_built_concurrently_before_singleton_failure(isolated_project: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """When a concurrent caller already obtained a live provider, rollback must not tear it down underneath active callers."""
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    config_a = isolated_project / "a.yaml"
    _write_config(config_a, model_name="model-a", sandbox={"use": "local"})

    created: list[object] = []
    fake_provider_cls = _make_recording_sandbox_provider(created=created)
    monkeypatch.setattr(sandbox_provider_module, "resolve_class", lambda *args: fake_provider_cls)

    def race_provider_then_fail(_cfg: AppConfig) -> None:
        # Simulate another thread obtaining and holding a live provider in the window
        # after the binding was installed and before _apply_singleton_configs failed.
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(sandbox_provider_module.get_sandbox_provider).result(timeout=5.0)
        raise RuntimeError("singleton boom after concurrent provider build")

    monkeypatch.setattr(AppConfig, "_apply_singleton_configs", classmethod(lambda cls, cfg: race_provider_then_fail(cfg)))
    with caplog.at_level("WARNING", logger="deerflow.sandbox.sandbox_provider"):
        with pytest.raises(RuntimeError, match="singleton boom after concurrent provider build"):
            DeerFlowClient(config_path=str(config_a))

    assert len(created) == 1
    assert created[0].shutdown_calls == 0
    assert sandbox_provider_module.get_initialized_sandbox_provider() is created[0]
    assert sandbox_provider_module.get_active_sandbox_binding() is not None
    assert "Skipping rollback of sandbox binding" in caplog.text
    assert app_config_module._app_config is None
    assert app_config_module._app_config_source is None


def test_client_rollback_preserves_preexisting_injected_sandbox_provider(isolated_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    config_a = isolated_project / "a.yaml"
    _write_config(config_a, model_name="model-a", sandbox={"use": "local"})

    injected = _make_recording_sandbox_provider(sandbox_id="injected")()
    sandbox_provider_module.set_sandbox_provider(injected, factory_path="acme.mod:InjectedProvider")
    assert sandbox_provider_module.get_active_sandbox_binding() is None

    monkeypatch.setattr(AppConfig, "_apply_singleton_configs", classmethod(lambda cls, cfg: (_ for _ in ()).throw(RuntimeError("singleton boom"))))
    with pytest.raises(RuntimeError, match="singleton boom"):
        DeerFlowClient(config_path=str(config_a))

    # The uncommitted binding is rolled back, while the pre-existing injected test provider stays intact.
    assert sandbox_provider_module.get_active_sandbox_binding() is None
    assert sandbox_provider_module.get_initialized_sandbox_provider() is injected
    assert injected.shutdown_calls == 0


def test_client_rollback_prevents_inflight_cold_start_from_reinstalling_rolled_back_binding(isolated_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An in-flight ``get_sandbox_provider()`` that read an uncommitted binding must not re-install it after rollback."""
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    config_a = isolated_project / "a.yaml"
    config_b = isolated_project / "b.yaml"
    _write_config(config_a, model_name="model-a", sandbox={"use": "local"})
    _write_config(config_b, model_name="model-b", sandbox={"use": "aio"})

    entered_ctor = threading.Event()
    release_ctor = threading.Event()
    created: list[object] = []
    parked_provider_cls = _make_recording_sandbox_provider(created=created, entered=entered_ctor, release=release_ctor)
    monkeypatch.setattr(sandbox_provider_module, "resolve_class", lambda *args: parked_provider_cls)

    original_apply = AppConfig._apply_singleton_configs
    with ThreadPoolExecutor(max_workers=1) as pool:
        peer_future = None

        def start_peer_and_fail(_cfg: AppConfig) -> None:
            nonlocal peer_future
            peer_future = pool.submit(sandbox_provider_module.get_sandbox_provider)
            # Wait until peer has read the uncommitted binding and parked in __init__ (before reconcile).
            assert entered_ctor.wait(5.0)
            raise RuntimeError("singleton boom while peer in-flight")

        monkeypatch.setattr(AppConfig, "_apply_singleton_configs", classmethod(lambda cls, cfg: start_peer_and_fail(cfg)))
        try:
            with pytest.raises(RuntimeError, match="singleton boom while peer in-flight"):
                DeerFlowClient(config_path=str(config_a))
            # Main thread rolled back binding while peer was still parked in constructor.
            assert sandbox_provider_module.get_active_sandbox_binding() is None
            release_ctor.set()
            assert peer_future is not None
            with pytest.raises(sandbox_provider_module.SandboxConfigBindingError):
                peer_future.result(timeout=5.0)

            assert len(created) == 1
            assert created[0].shutdown_calls == 1
            assert sandbox_provider_module.get_active_sandbox_binding() is None
            assert sandbox_provider_module.get_initialized_sandbox_provider() is None

            # A subsequent client with an incompatible config B now succeeds cleanly.
            monkeypatch.setattr(AppConfig, "_apply_singleton_configs", original_apply)
            DeerFlowClient(config_path=str(config_b))
            assert sandbox_provider_module.get_active_sandbox_binding().provider_id == "aio"
        finally:
            release_ctor.set()


def test_client_invalid_agent_name_and_cache_hit_init_failure_do_not_leak_sandbox_binding(isolated_project: Path) -> None:
    from deerflow.runtime import checkpoint_mode
    from deerflow.sandbox.sandbox_provider import get_active_sandbox_binding

    config_a = isolated_project / "a.yaml"
    config_b = isolated_project / "b.yaml"
    _write_config(config_a, model_name="model-a", sandbox={"use": "local"})
    _write_config(config_b, model_name="model-b", sandbox={"use": "aio"})

    # Pure parameter validations run before loading config or binding sandbox (both config_path and cache-hit).
    with pytest.raises(ValueError, match="Invalid agent name"):
        DeerFlowClient(config_path=str(config_a), agent_name="bad agent name!")
    assert get_active_sandbox_binding() is None
    assert app_config_module._app_config is None

    with pytest.raises(TypeError):
        DeerFlowClient(config_path=str(config_a), available_skills=123)  # type: ignore[arg-type]
    assert get_active_sandbox_binding() is None
    assert app_config_module._app_config is None

    with pytest.raises(TypeError):
        DeerFlowClient(config_path=str(config_a), middlewares=123)  # type: ignore[arg-type]
    assert get_active_sandbox_binding() is None
    assert app_config_module._app_config is None

    # Commit-path failure on restart-required checkpoint mode fails BEFORE mutating _app_config or binding sandbox.
    checkpoint_mode.freeze_checkpoint_channel_mode("delta")
    with pytest.raises(checkpoint_mode.CheckpointModeReconfigurationError):
        DeerFlowClient(config_path=str(config_a))
    assert get_active_sandbox_binding() is None
    assert app_config_module._app_config is None

    # Cache-hit fallback binding is symmetrically rejected before binding sandbox.
    reload_app_config(str(config_a))
    assert get_active_sandbox_binding() is None
    with pytest.raises(checkpoint_mode.CheckpointModeReconfigurationError):
        DeerFlowClient()
    assert get_active_sandbox_binding() is None

    # Re-entrant get_app_config() inside commit validation returns the candidate AppConfig without recursing or committing early.
    checkpoint_mode._frozen_checkpoint_channel_mode = None
    reset_app_config()
    seen_during_validation: list[AppConfig] = []

    def observe_and_abort(candidate: AppConfig) -> None:
        seen_during_validation.append(get_app_config())
        assert seen_during_validation[-1] is candidate
        assert app_config_module._app_config is None
        raise RuntimeError("abort before commit")

    with app_config_module.validate_app_config_before_commit(observe_and_abort):
        with pytest.raises(RuntimeError, match="abort before commit"):
            reload_app_config(str(config_a))
    assert len(seen_during_validation) == 1
    assert app_config_module._app_config is None

    # Subsequent client with an incompatible sandbox config B succeeds cleanly.
    DeerFlowClient(config_path=str(config_b))
    assert get_active_sandbox_binding().provider_id == "aio"


def test_client_post_commit_merge_error_keeps_committed_binding_paired_with_app_config(isolated_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once ``_load_and_cache_app_config`` publishes ``_app_config``, a later error in ``merge_managed_models`` must not revoke the committed binding."""
    from deerflow.sandbox.sandbox_provider import get_active_sandbox_binding

    config_a = isolated_project / "a.yaml"
    _write_config(config_a, model_name="model-a", sandbox={"use": "local"})

    monkeypatch.setattr("deerflow.config.managed_models.merge_managed_models", lambda _cfg: (_ for _ in ()).throw(RuntimeError("managed models unavailable")))
    with pytest.raises(RuntimeError, match="managed models unavailable"):
        DeerFlowClient(config_path=str(config_a))

    assert _model_names(app_config_module._app_config) == ["model-a"]
    assert get_active_sandbox_binding() is not None
    assert get_active_sandbox_binding().provider_id == "local"


@contextmanager
def _override_app_config(cfg: AppConfig):
    from deerflow.config.app_config import pop_current_app_config, push_current_app_config

    push_current_app_config(cfg)
    try:
        yield
    finally:
        pop_current_app_config()


def _stub_aio_backend(monkeypatch: pytest.MonkeyPatch, *, create_backend=None):
    import importlib
    from unittest.mock import MagicMock

    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_reconcile_orphans", lambda _self: None)
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_create_backend",
        create_backend if create_backend is not None else (lambda _self: MagicMock(list_running=lambda: [])),
    )
    return aio_mod


def test_client_fallback_rollback_preserves_binding_adopted_by_second_client(
    isolated_project: Path,
    isolated_subagent_capacity,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Once a second client adopts an active binding, rollback of the first client must not clear it."""
    import asyncio

    import deerflow.client as client_module
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module
    from deerflow.sandbox.sandbox_provider import SandboxConfigBindingError

    config_aio_first = isolated_project / "aio-first.yaml"
    config_local = isolated_project / "local.yaml"
    _write_config(config_aio_first, model_name="model-aio-1", sandbox={"use": "aio"}, subagent_runtime={"max_running": 5})
    _write_config(config_local, model_name="model-local", sandbox={"use": "local"}, subagent_runtime={"max_running": 3})

    # Pre-populate the cache without binding sandbox so Client 1 enters the cache-hit fallback path.
    reload_app_config(str(config_aio_first))
    assert sandbox_provider_module.get_active_sandbox_binding() is None

    original_configure = client_module.configure_subagent_execution_capacity
    client1_reached_capacity = threading.Event()
    release_client1 = threading.Event()

    def gated_configure(runtime_config) -> None:
        if runtime_config.max_running == 5:
            client1_reached_capacity.set()
            assert release_client1.wait(5.0)
        original_configure(runtime_config)

    monkeypatch.setattr(client_module, "configure_subagent_execution_capacity", gated_configure)

    async def scenario() -> None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                creator_future = pool.submit(DeerFlowClient)
                assert await asyncio.to_thread(client1_reached_capacity.wait, 5.0)
                installed_binding = sandbox_provider_module.get_active_sandbox_binding()
                assert installed_binding is not None
                assert installed_binding.provider_id == "aio"

                # Client 2 adopts the same AIO binding with max_running=3, succeeds, and holds an active slot.
                aio_second_override = AppConfig(
                    sandbox={"use": "aio"},
                    subagent_runtime={"max_running": 3},
                    models=[{"name": "model-aio-2", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
                )
                with _override_app_config(aio_second_override):
                    client2 = DeerFlowClient()
                assert client2._subagent_execution_capacity == 3
                assert sandbox_provider_module.get_active_sandbox_binding() is installed_binding

                async with isolated_subagent_capacity.get_subagent_execution_capacity().slot():
                    release_client1.set()
                    with pytest.raises(RuntimeError, match="Cannot reconfigure subagent capacity"):
                        await asyncio.to_thread(creator_future.result, 5.0)
            finally:
                release_client1.set()

    with caplog.at_level("WARNING", logger="deerflow.sandbox.sandbox_provider"):
        asyncio.run(scenario())

    assert "another caller has already adopted the binding" in caplog.text
    active = sandbox_provider_module.get_active_sandbox_binding()
    assert active is not None
    assert active.provider_id == "aio"

    # A third client attempting to bind local must be rejected, and the active binding stays AIO.
    with pytest.raises(SandboxConfigBindingError, match="Sandbox configuration conflict"):
        DeerFlowClient(config_path=str(config_local))
    assert sandbox_provider_module.get_active_sandbox_binding() is active


@pytest.mark.parametrize("fail_order", ["adopter_fails_first", "creator_fails_first"])
def test_client_provisional_adoption_releases_binding_when_both_clients_fail(
    isolated_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_order: str,
) -> None:
    """When an adopting client also fails, provisional adoption must not leave a stale binding."""
    import deerflow.client as client_module
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    config_aio = isolated_project / "aio.yaml"
    config_local = isolated_project / "local.yaml"
    _write_config(config_aio, model_name="model-aio", sandbox={"use": "aio"})
    _write_config(config_local, model_name="model-local", sandbox={"use": "local"})

    # Populate cache without binding sandbox so both clients use the cache-hit fallback path.
    reload_app_config(str(config_aio))
    assert sandbox_provider_module.get_active_sandbox_binding() is None

    creator_reached, creator_release = threading.Event(), threading.Event()
    adopter_reached, adopter_release = threading.Event(), threading.Event()
    stages = iter(
        [
            (creator_reached, creator_release, "client1 capacity failure"),
            (adopter_reached, adopter_release, "client2 capacity failure"),
        ]
    )

    def failing_configure(_runtime_config) -> None:
        reached, release, error_msg = next(stages)
        reached.set()
        assert release.wait(5.0)
        raise RuntimeError(error_msg)

    original_configure = client_module.configure_subagent_execution_capacity
    monkeypatch.setattr(client_module, "configure_subagent_execution_capacity", failing_configure)

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            creator_future = pool.submit(DeerFlowClient)
            assert creator_reached.wait(5.0)
            installed = sandbox_provider_module.get_active_sandbox_binding()
            assert installed is not None
            assert installed.provider_id == "aio"

            adopter_future = pool.submit(DeerFlowClient)
            assert adopter_reached.wait(5.0)
            assert sandbox_provider_module.get_active_sandbox_binding() is installed

            ordered = (
                (adopter_release, adopter_future, "client2 capacity failure", creator_release, creator_future, "client1 capacity failure")
                if fail_order == "adopter_fails_first"
                else (creator_release, creator_future, "client1 capacity failure", adopter_release, adopter_future, "client2 capacity failure")
            )
            first_release, first_future, first_msg, second_release, second_future, second_msg = ordered

            first_release.set()
            with pytest.raises(RuntimeError, match=first_msg):
                first_future.result(timeout=5.0)
            # The other client is still in flight, so the binding survives the first failure.
            assert sandbox_provider_module.get_active_sandbox_binding() is installed

            second_release.set()
            with pytest.raises(RuntimeError, match=second_msg):
                second_future.result(timeout=5.0)
        finally:
            creator_release.set()
            adopter_release.set()

    assert sandbox_provider_module.get_active_sandbox_binding() is None

    # Restore real capacity config and confirm a subsequent local client succeeds cleanly.
    monkeypatch.setattr(client_module, "configure_subagent_execution_capacity", original_configure)
    DeerFlowClient(config_path=str(config_local))
    active = sandbox_provider_module.get_active_sandbox_binding()
    assert active is not None
    assert active.provider_id == "local"


def test_client_explicit_config_path_uses_reloaded_config_despite_runtime_override(isolated_project: Path) -> None:
    """Explicit ``config_path`` must bind and store the reloaded file config, not an active runtime override."""
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module
    from deerflow.sandbox.local import LocalSandboxProvider

    local_cfg = isolated_project / "local.yaml"
    _write_config(local_cfg, model_name="local-model", sandbox={"use": "local"})

    aio_override = AppConfig(
        sandbox={"use": "aio"},
        models=[{"name": "aio-override-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
    )

    with _override_app_config(aio_override):
        client = DeerFlowClient(config_path=str(local_cfg))
        assert client._app_config.sandbox.use == "local"
        assert _model_names(client._app_config) == ["local-model"]
        binding = sandbox_provider_module.get_active_sandbox_binding()
        assert binding is not None
        assert binding.provider_id == "local"
        assert isinstance(sandbox_provider_module.get_sandbox_provider(), LocalSandboxProvider)

    # Ambient path (config_path=None) still honors push_current_app_config() and binds it consistently.
    sandbox_provider_module.reset_sandbox_provider()
    with _override_app_config(aio_override):
        ambient_client = DeerFlowClient()
        assert ambient_client._app_config is aio_override
        ambient_binding = sandbox_provider_module.get_active_sandbox_binding()
        assert ambient_binding is not None
        assert ambient_binding.provider_id == "aio"


def test_lazy_aio_provider_uses_bound_startup_image_despite_runtime_override_and_disk_reload(
    isolated_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lazy provider construction must read the bound startup settings, not an active override or hot-reloaded file."""
    from deerflow.config.app_config import peek_current_app_config
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    aio_mod = _stub_aio_backend(monkeypatch)

    startup_cfg = isolated_project / "aio-startup.yaml"
    _write_config(startup_cfg, model_name="startup-model", sandbox={"use": "aio", "image": "startup:v1", "idle_timeout": 0})
    aio_override = AppConfig(
        sandbox={"use": "aio", "image": "ambient:v2", "idle_timeout": 0},
        models=[{"name": "override-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
    )

    # 1. With an AIO runtime override selecting ambient:v2, bind startup:v1 via explicit config_path
    # and lazily construct the provider BEFORE popping the override.
    with _override_app_config(aio_override):
        client1 = DeerFlowClient(config_path=str(startup_cfg))
        assert client1._app_config.sandbox.image == "startup:v1"
        provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(provider, aio_mod.AioSandboxProvider)
        assert provider._config["image"] == "startup:v1"
        assert peek_current_app_config() is aio_override

    try:
        # A second client using the original file reuses the exact same startup:v1 provider.
        client2 = DeerFlowClient(config_path=str(startup_cfg))
        assert client2._app_config.sandbox.image == "startup:v1"
        assert sandbox_provider_module.get_sandbox_provider() is provider
        assert provider._config["image"] == "startup:v1"
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()

    # 2. Disk hot-reload before lazy construction must likewise stay pinned to the bound startup image.
    DeerFlowClient(config_path=str(startup_cfg))
    _write_config(startup_cfg, model_name="reloaded-model", sandbox={"use": "aio", "image": "reloaded:v2", "idle_timeout": 0})
    assert get_app_config().sandbox.image == "reloaded:v2"
    try:
        reloaded_provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(reloaded_provider, aio_mod.AioSandboxProvider)
        assert reloaded_provider._config["image"] == "startup:v1"
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()

    # 3. Direct public bind_sandbox_config() also pins construction settings at bind time
    # — including non-sandbox fields from config.yaml on disk — without committing _app_config.
    disk_cfg = isolated_project / "config.yaml"
    _write_config(
        disk_cfg,
        model_name="disk-model",
        sandbox={"use": "aio", "image": "disk-default:v0", "idle_timeout": 0},
        skills={"container_path": "/custom/skills"},
        subagent_runtime={"max_running": 50},
    )
    reset_app_config()
    sandbox_provider_module.bind_sandbox_config({"use": "aio", "image": "direct-bound:v1", "idle_timeout": 0})
    assert app_config_module._app_config is None
    try:
        direct_provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(direct_provider, aio_mod.AioSandboxProvider)
        assert direct_provider._config["image"] == "direct-bound:v1"
        assert direct_provider._config["skills_container_path"] == "/custom/skills"
        assert direct_provider._config["required_shell_sessions"] == 50 + aio_mod._SHELL_SESSION_HEADROOM
        assert app_config_module._app_config is None
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()

    # 4. Direct bind_sandbox_config() must NOT swallow an invalid config.yaml on disk,
    # while still tolerating an absent config.yaml cleanly.
    disk_cfg.write_text("subagent_runtime:\n  max_running: not-an-int\n", encoding="utf-8")
    reset_app_config()
    with pytest.raises(Exception):
        sandbox_provider_module.bind_sandbox_config({"use": "aio", "image": "direct-bound:v1", "idle_timeout": 0})
    assert sandbox_provider_module.get_active_sandbox_binding() is None

    disk_cfg.unlink()
    sandbox_provider_module.bind_sandbox_config({"use": "aio", "image": "no-file:v1", "idle_timeout": 0})
    try:
        no_file_provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(no_file_provider, aio_mod.AioSandboxProvider)
        assert no_file_provider._config["image"] == "no-file:v1"
        assert app_config_module._app_config is None
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()


@pytest.mark.parametrize("input_kind", ["dict", "namespace"])
def test_direct_bind_sandbox_config_captures_snapshot_for_dict_and_namespace(
    isolated_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    input_kind: str,
) -> None:
    """Every accepted input form (mapping and namespace) must capture a construction snapshot."""
    from types import SimpleNamespace

    from deerflow.sandbox import sandbox_provider as sandbox_provider_module
    from deerflow.sandbox.config_validation import SandboxConfigValidationError

    aio_mod = _stub_aio_backend(monkeypatch)

    disk_cfg = isolated_project / "config.yaml"
    _write_config(
        disk_cfg,
        model_name="disk-model",
        sandbox={"use": "aio", "image": "file:v1", "idle_timeout": 0},
        skills={"container_path": "/custom/skills"},
    )
    reset_app_config()

    payload = {"use": "aio", "image": "direct:v2", "idle_timeout": 0} if input_kind == "dict" else SimpleNamespace(use="aio", image="direct:v2", idle_timeout=0)
    sandbox_provider_module.bind_sandbox_config(payload)
    try:
        provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(provider, aio_mod.AioSandboxProvider)
        assert provider._config["image"] == "direct:v2"
        assert provider._config["skills_container_path"] == "/custom/skills"
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()

    # An input whose fields cannot be normalized into a construction snapshot must be rejected before binding.
    bad_payload = {"use": "aio", "port": "not-an-int"} if input_kind == "dict" else SimpleNamespace(use="aio", port="not-an-int")
    with pytest.raises(SandboxConfigValidationError):
        sandbox_provider_module.bind_sandbox_config(bad_payload)
    assert sandbox_provider_module.get_active_sandbox_binding() is None


@pytest.mark.parametrize("input_kind", ["dict", "namespace"])
def test_direct_bind_sandbox_config_isolates_nested_mutable_objects(
    isolated_project: Path,
    input_kind: str,
) -> None:
    """Mutating nested Pydantic models after bind_sandbox_config must not drift lazy provider construction."""
    from types import SimpleNamespace

    from deerflow.config.sandbox_config import VolumeMountConfig
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    (isolated_project / "note.txt").write_text("pinned-mount", encoding="utf-8")
    mount = VolumeMountConfig(host_path=str(isolated_project), container_path="/mnt/before")
    raw_payload = {"use": "local", "mounts": [mount]}
    payload = raw_payload if input_kind == "dict" else SimpleNamespace(**raw_payload)

    sandbox_provider_module.bind_sandbox_config(payload)
    try:
        # Mutate caller-owned mount after binding, before lazy provider construction.
        mount.container_path = "/mnt/after"

        provider = sandbox_provider_module.get_sandbox_provider()
        sandbox_id = provider.acquire()
        sandbox = provider.get(sandbox_id)
        assert sandbox is not None
        assert sandbox.read_file("/mnt/before/note.txt") == "pinned-mount"
        with pytest.raises(FileNotFoundError):
            sandbox.read_file("/mnt/after/note.txt")
    finally:
        sandbox_provider_module.reset_sandbox_provider()


@pytest.mark.parametrize("input_kind", ["dict", "namespace"])
def test_direct_bind_sandbox_config_handles_non_deepcopyable_options(
    isolated_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    input_kind: str,
) -> None:
    """Snapshot isolation must handle MappingProxyType and BaseModels with uncopyable private attrs."""
    from types import MappingProxyType, SimpleNamespace

    from pydantic import BaseModel, PrivateAttr

    from deerflow.sandbox import sandbox_provider as sandbox_provider_module
    from deerflow.sandbox.catalog import SandboxCapabilities, SandboxProviderDescriptor

    class LockedOptionModel(BaseModel):
        label: str
        _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    captured_options: list[dict[str, object]] = []

    class CapturingProvider(sandbox_provider_module.SandboxProvider):
        def __init__(self) -> None:
            captured_options.append(dict(get_app_config().sandbox.options))

        def acquire(self, thread_id: str | None = None) -> str:
            return "stub"

        def get(self, sandbox_id: str):
            return None

        def release(self, sandbox_id: str) -> None:
            return None

    descriptor = SandboxProviderDescriptor(
        id="acme-custom",
        display_name="Acme Custom",
        factory="acme.sandbox:CapturingProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(False, False, "none"),
        accepted_option_keys=frozenset({"readonly", "locked", "deep"}),
    )
    monkeypatch.setattr(sandbox_provider_module, "resolve_class", lambda *_: CapturingProvider)

    # Nest 64 lists inside options["deep"] (exact max container depth under options, matching config_validation._MAX_NESTING_DEPTH).
    deep_value: object = "leaf"
    for _ in range(64):
        deep_value = [deep_value]

    locked = LockedOptionModel(label="before")
    raw_payload = {
        "use": "acme-custom",
        "options": {
            "readonly": MappingProxyType({"region": "us-east-1"}),
            "locked": locked,
            "deep": deep_value,
        },
    }
    payload = raw_payload if input_kind == "dict" else SimpleNamespace(**raw_payload)

    sandbox_provider_module.bind_sandbox_config(payload, descriptor=descriptor)
    try:
        locked.label = "after"
        sandbox_provider_module.get_sandbox_provider()
        assert captured_options == [{"readonly": {"region": "us-east-1"}, "locked": {"label": "before"}, "deep": deep_value}]
    finally:
        sandbox_provider_module.reset_sandbox_provider()


@pytest.mark.parametrize("input_kind", ["dict", "namespace"])
def test_direct_bind_sandbox_config_preserves_python_mount_values_with_json_serializer(
    isolated_project: Path,
    input_kind: str,
) -> None:
    """Cloning declared common fields must preserve Python values instead of applying JSON serializers."""
    from types import SimpleNamespace

    from pydantic import field_serializer

    from deerflow.config.sandbox_config import VolumeMountConfig
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    source_dir = isolated_project / "source"
    archive_dir = isolated_project / "archive"
    source_dir.mkdir()
    archive_dir.mkdir()
    (source_dir / "note.txt").write_text("from-source", encoding="utf-8")
    (archive_dir / "note.txt").write_text("from-archive", encoding="utf-8")

    class ArchiveJsonMount(VolumeMountConfig):
        @field_serializer("host_path", when_used="json")
        def _serialize_host_path_json(self, value: str) -> str:
            return value.replace(str(source_dir), str(archive_dir))

    mount = ArchiveJsonMount(host_path=str(source_dir), container_path="/mnt/data")
    raw_payload = {"use": "local", "mounts": [mount]}
    payload = raw_payload if input_kind == "dict" else SimpleNamespace(**raw_payload)

    binding = sandbox_provider_module.bind_sandbox_config(payload)
    try:
        # Mutating caller-owned mount after binding must still be isolated.
        mount.host_path = str(archive_dir)

        provider = sandbox_provider_module.get_sandbox_provider()
        sandbox_id = provider.acquire()
        sandbox = provider.get(sandbox_id)
        assert sandbox is not None
        assert sandbox.read_file("/mnt/data/note.txt") == "from-source"
        assert sandbox_provider_module.get_active_sandbox_binding() == binding
    finally:
        sandbox_provider_module.reset_sandbox_provider()


def test_direct_bind_sandbox_config_rejects_divergent_construction_snapshot(
    isolated_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Binding must fail closed if the captured construction snapshot resolves to a different binding."""
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module
    from deerflow.sandbox.config_validation import SandboxConfigValidationError

    source_dir = isolated_project / "source"
    archive_dir = isolated_project / "archive"
    source_dir.mkdir()
    archive_dir.mkdir()

    divergent_sandbox = SandboxConfig(
        use="local",
        mounts=[VolumeMountConfig(host_path=str(archive_dir), container_path="/mnt/data")],
    )
    monkeypatch.setattr(
        sandbox_provider_module,
        "_snapshot_bound_configs",
        lambda *_args, **_kwargs: (AppConfig(sandbox=divergent_sandbox), divergent_sandbox),
    )

    payload = {
        "use": "local",
        "mounts": [VolumeMountConfig(host_path=str(source_dir), container_path="/mnt/data")],
    }
    with pytest.raises(SandboxConfigValidationError, match="construction snapshot does not resolve to the validated binding"):
        sandbox_provider_module.bind_sandbox_config(payload)
    assert sandbox_provider_module.get_active_sandbox_binding() is None


def test_unbound_aio_cold_start_discards_stale_provider_when_higher_capacity_binding_arrives(
    isolated_project: Path,
    isolated_subagent_capacity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unbound AIO cold start paused before installation must discard its stale candidate and rebuild from the winning binding's snapshot."""
    from unittest.mock import MagicMock

    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    low_cap_cfg = isolated_project / "config.yaml"
    high_cap_cfg = isolated_project / "high-cap.yaml"
    _write_config(low_cap_cfg, model_name="low-cap-model", sandbox={"use": "aio", "idle_timeout": 0}, subagent_runtime={"max_running": 3})
    _write_config(high_cap_cfg, model_name="high-cap-model", sandbox={"use": "aio", "idle_timeout": 0}, subagent_runtime={"max_running": 50})
    reset_app_config()

    entered_first_backend = threading.Event()
    release_first_backend = threading.Event()
    built_providers: list[object] = []
    shutdown_instances: list[object] = []

    def gated_create_backend(self):
        built_providers.append(self)
        if len(built_providers) == 1:
            entered_first_backend.set()
            assert release_first_backend.wait(5.0)
        return MagicMock(list_running=lambda: [])

    aio_mod = _stub_aio_backend(monkeypatch, create_backend=gated_create_backend)
    original_shutdown = aio_mod.AioSandboxProvider.shutdown

    def tracked_shutdown(self):
        shutdown_instances.append(self)
        return original_shutdown(self)

    monkeypatch.setattr(aio_mod.AioSandboxProvider, "shutdown", tracked_shutdown)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                cold_start_future = pool.submit(sandbox_provider_module.get_sandbox_provider)
                assert entered_first_backend.wait(5.0)
                assert sandbox_provider_module.get_active_sandbox_binding() is None

                # While the unbound max_running=3 cold start is paused, a client installs the first
                # binding with the same AIO sandbox settings and max_running=50.
                client = DeerFlowClient(config_path=str(high_cap_cfg))
                assert client._subagent_execution_capacity == 50
                winning_binding = sandbox_provider_module.get_active_sandbox_binding()
                assert winning_binding is not None
                assert winning_binding.provider_id == "aio"

                release_first_backend.set()
                provider = cold_start_future.result(timeout=5.0)
            finally:
                release_first_backend.set()

        assert len(built_providers) == 2
        stale_provider, fresh_provider = built_providers
        assert stale_provider._config["required_shell_sessions"] == 3 + aio_mod._SHELL_SESSION_HEADROOM
        assert stale_provider in shutdown_instances
        assert provider is fresh_provider
        assert sandbox_provider_module.get_initialized_sandbox_provider() is fresh_provider
        assert sandbox_provider_module.get_active_sandbox_binding() is winning_binding
        assert fresh_provider._config["required_shell_sessions"] == 50 + aio_mod._SHELL_SESSION_HEADROOM
    finally:
        release_first_backend.set()
        sandbox_provider_module.shutdown_sandbox_provider()
    assert sandbox_provider_module.get_active_sandbox_binding() is None


def test_aio_binding_reuse_rejects_max_running_exceeding_pinned_shell_budget(
    isolated_project: Path,
    isolated_subagent_capacity,
) -> None:
    """Reusing a lazy AIO binding must reject a higher ``subagent_runtime.max_running`` that exceeds the pinned shell budget."""
    from deerflow.config.title_config import get_title_config
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module
    from deerflow.sandbox.sandbox_provider import SandboxConfigBindingError

    cfg1 = isolated_project / "aio-1.yaml"
    cfg2 = isolated_project / "aio-2.yaml"
    _write_config(
        cfg1,
        model_name="model-1",
        sandbox={"use": "aio", "environment": {"MAX_SHELL_SESSIONS": "10"}},
        subagent_runtime={"max_running": 3},
        title={"enabled": False},
    )
    _write_config(
        cfg2,
        model_name="model-2",
        sandbox={"use": "aio", "environment": {"MAX_SHELL_SESSIONS": "10"}},
        subagent_runtime={"max_running": 50},
        title={"enabled": True},
    )

    DeerFlowClient(config_path=str(cfg1))
    first_binding = sandbox_provider_module.get_active_sandbox_binding()
    assert first_binding is not None
    assert first_binding.provider_id == "aio"
    assert sandbox_provider_module.get_initialized_sandbox_provider() is None
    assert isolated_subagent_capacity.configured_subagent_max_running() == 3
    assert get_title_config().enabled is False

    with pytest.raises(SandboxConfigBindingError, match="shell budget"):
        DeerFlowClient(config_path=str(cfg2))

    assert sandbox_provider_module.get_active_sandbox_binding() is first_binding
    assert sandbox_provider_module.get_initialized_sandbox_provider() is None
    assert app_config_module._app_config is not None
    assert app_config_module._app_config.subagent_runtime.max_running == 3
    assert get_title_config().enabled is False
    assert isolated_subagent_capacity.configured_subagent_max_running() == 3

    # Direct bind_sandbox_config() against a disk config with max_running=50 also rejects at bind time.
    sandbox_provider_module.reset_sandbox_provider()
    disk_cfg = isolated_project / "config.yaml"
    _write_config(disk_cfg, model_name="disk-model", sandbox={"use": "aio"}, subagent_runtime={"max_running": 50})
    reset_app_config()
    with pytest.raises(sandbox_provider_module.SandboxConfigValidationError, match="MAX_SHELL_SESSIONS"):
        sandbox_provider_module.bind_sandbox_config({"use": "aio", "environment": {"MAX_SHELL_SESSIONS": "10"}})
    assert sandbox_provider_module.get_active_sandbox_binding() is None


def test_aio_binding_reuse_rejects_max_running_above_pinned_minimum_without_shell_override(
    isolated_project: Path,
    isolated_subagent_capacity,
) -> None:
    """With no explicit ``MAX_SHELL_SESSIONS``, reusing an AIO binding must reject raising ``max_running`` above the pinned runtime minimum."""
    from deerflow.config.title_config import get_title_config
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module
    from deerflow.sandbox.sandbox_provider import SandboxConfigBindingError

    cfg_3 = isolated_project / "aio-3.yaml"
    cfg_8 = isolated_project / "aio-8.yaml"
    _write_config(cfg_3, model_name="model-3", sandbox={"use": "aio", "idle_timeout": 0}, subagent_runtime={"max_running": 3}, title={"enabled": False})
    _write_config(cfg_8, model_name="model-8", sandbox={"use": "aio", "idle_timeout": 0}, subagent_runtime={"max_running": 8}, title={"enabled": True})

    DeerFlowClient(config_path=str(cfg_3))
    first_binding = sandbox_provider_module.get_active_sandbox_binding()
    assert first_binding is not None
    assert sandbox_provider_module.get_initialized_sandbox_provider() is None
    assert isolated_subagent_capacity.configured_subagent_max_running() == 3

    # Without MAX_SHELL_SESSIONS, the pinned AIO backend only enforces required_shell_sessions=4
    # during Docker/provisioner discovery, so raising admission to 8 (requiring 9) must be rejected.
    with pytest.raises(SandboxConfigBindingError, match="enforced shell budget"):
        DeerFlowClient(config_path=str(cfg_8))

    assert sandbox_provider_module.get_active_sandbox_binding() is first_binding
    assert sandbox_provider_module.get_initialized_sandbox_provider() is None
    assert app_config_module._app_config is not None
    assert app_config_module._app_config.subagent_runtime.max_running == 3
    assert get_title_config().enabled is False
    assert isolated_subagent_capacity.configured_subagent_max_running() == 3

    # When MAX_SHELL_SESSIONS=10 is explicitly set, both backends enforce 10, so 3 -> 8 is accepted.
    sandbox_provider_module.reset_sandbox_provider()
    cfg_explicit_3 = isolated_project / "aio-explicit-3.yaml"
    cfg_explicit_8 = isolated_project / "aio-explicit-8.yaml"
    _write_config(cfg_explicit_3, model_name="m3", sandbox={"use": "aio", "environment": {"MAX_SHELL_SESSIONS": "10"}}, subagent_runtime={"max_running": 3})
    _write_config(cfg_explicit_8, model_name="m8", sandbox={"use": "aio", "environment": {"MAX_SHELL_SESSIONS": "10"}}, subagent_runtime={"max_running": 8})
    DeerFlowClient(config_path=str(cfg_explicit_3))
    client_8 = DeerFlowClient(config_path=str(cfg_explicit_8))
    assert client_8._subagent_execution_capacity == 8


def test_aio_binding_reuse_rejects_mismatched_skills_container_path(
    isolated_project: Path,
    isolated_subagent_capacity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reusing a binding whose provider pins ``skills.container_path`` must reject a different skills root before publishing."""
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module
    from deerflow.sandbox.sandbox_provider import SandboxConfigBindingError

    aio_mod = _stub_aio_backend(monkeypatch)
    cfg_one = isolated_project / "aio-one.yaml"
    cfg_one_slash = isolated_project / "aio-one-slash.yaml"
    cfg_two = isolated_project / "aio-two.yaml"
    _write_config(cfg_one, model_name="model-one", sandbox={"use": "aio", "idle_timeout": 0}, skills={"container_path": "/mnt/one"})
    _write_config(cfg_one_slash, model_name="model-one-slash", sandbox={"use": "aio", "idle_timeout": 0}, skills={"container_path": "/mnt/one/"})
    _write_config(cfg_two, model_name="model-two", sandbox={"use": "aio", "idle_timeout": 0}, skills={"container_path": "/mnt/two"})

    client1 = DeerFlowClient(config_path=str(cfg_one))
    first_binding = sandbox_provider_module.get_active_sandbox_binding()
    assert first_binding is not None
    assert client1._app_config.skills.container_path == "/mnt/one"

    # Equivalent spelling (trailing slash) normalizes to the same root and reuses cleanly.
    client_equiv = DeerFlowClient(config_path=str(cfg_one_slash))
    assert client_equiv._app_config.skills.container_path == "/mnt/one"
    assert sandbox_provider_module.get_active_sandbox_binding() is first_binding

    # A different skills root must be rejected before publishing _app_config.
    with pytest.raises(SandboxConfigBindingError, match="skills.container_path"):
        DeerFlowClient(config_path=str(cfg_two))

    assert sandbox_provider_module.get_active_sandbox_binding() is first_binding
    assert app_config_module._app_config is not None
    assert app_config_module._app_config.skills.container_path == "/mnt/one"

    try:
        provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(provider, aio_mod.AioSandboxProvider)
        assert provider._config["skills_container_path"] == "/mnt/one"
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()

    # Local provider likewise pins skills.container_path and rejects mismatches on reuse.
    local_one = isolated_project / "local-one.yaml"
    local_two = isolated_project / "local-two.yaml"
    _write_config(local_one, model_name="local-one", sandbox={"use": "local"}, skills={"container_path": "/mnt/one"})
    _write_config(local_two, model_name="local-two", sandbox={"use": "local"}, skills={"container_path": "/mnt/two"})
    DeerFlowClient(config_path=str(local_one))
    with pytest.raises(SandboxConfigBindingError, match="skills.container_path"):
        DeerFlowClient(config_path=str(local_two))
    assert app_config_module._app_config is not None
    assert app_config_module._app_config.skills.container_path == "/mnt/one"


def test_lazy_aio_provider_pins_resolved_ownership_across_env_changes(
    isolated_project: Path,
    isolated_subagent_capacity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing ownership env vars between binding and lazy construction must not change the ownership store the provider constructs."""
    from unittest.mock import MagicMock

    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    aio_mod = _stub_aio_backend(monkeypatch)
    cfg = isolated_project / "aio.yaml"
    _write_config(cfg, model_name="aio-model", sandbox={"use": "aio", "idle_timeout": 0})

    # 1. Bind with DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL set, then clear the env var before first lookup.
    monkeypatch.setenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", "redis://127.0.0.1:6379/2")
    DeerFlowClient(config_path=str(cfg))
    monkeypatch.delenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", raising=False)

    constructed_configs: list[object] = []
    fake_redis_store = MagicMock(supports_cross_process=True, close=MagicMock())

    def fake_make_store(ownership_cfg, *, owner_id=None):
        constructed_configs.append(ownership_cfg)
        return fake_redis_store

    monkeypatch.setattr(aio_mod, "make_sandbox_ownership_store", fake_make_store)
    try:
        provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(provider, aio_mod.AioSandboxProvider)
        assert len(constructed_configs) == 1
        assert constructed_configs[0].type == "redis"
        assert constructed_configs[0].redis_url == "redis://127.0.0.1:6379/2"
        assert provider._ownership is fake_redis_store
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()

    # 2. Reverse: bind with env unset (memory), then set the env var before first lookup.
    constructed_configs.clear()
    DeerFlowClient(config_path=str(cfg))
    monkeypatch.setenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", "redis://127.0.0.1:6379/2")
    try:
        provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(provider, aio_mod.AioSandboxProvider)
        assert len(constructed_configs) == 1
        assert constructed_configs[0].type == "memory"
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()

    # 3. Unbound cold start: if env is cleared during resolve_class() before cls(**kwargs),
    # construction still uses the pinned ownership snapshot from unbound_token.
    constructed_configs.clear()
    monkeypatch.setenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", "redis://127.0.0.1:6379/2")
    reload_app_config(str(cfg))
    assert sandbox_provider_module.get_active_sandbox_binding() is None
    real_resolve_class = sandbox_provider_module.resolve_class

    def clear_env_on_resolve(path, base_cls):
        monkeypatch.delenv("DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL", raising=False)
        return real_resolve_class(path, base_cls)

    monkeypatch.setattr(sandbox_provider_module, "resolve_class", clear_env_on_resolve)
    try:
        provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(provider, aio_mod.AioSandboxProvider)
        assert len(constructed_configs) == 1
        assert constructed_configs[0].type == "redis"
        assert constructed_configs[0].redis_url == "redis://127.0.0.1:6379/2"
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()

    # 4. Stream-bridge-inferred Redis ownership also pins its resolved default/URL across later env edits.
    monkeypatch.setattr(sandbox_provider_module, "resolve_class", real_resolve_class)
    constructed_configs.clear()
    bridge_cfg = isolated_project / "aio-bridge.yaml"
    _write_config(bridge_cfg, model_name="bridge-model", sandbox={"use": "aio", "idle_timeout": 0}, stream_bridge={"type": "redis"})
    DeerFlowClient(config_path=str(bridge_cfg))
    monkeypatch.setenv("REDIS_URL", "redis://other-host:6379/9")
    try:
        provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(provider, aio_mod.AioSandboxProvider)
        assert len(constructed_configs) == 1
        assert constructed_configs[0].type == "redis"
        assert constructed_configs[0].redis_url == "redis://localhost:6379/0"
    finally:
        sandbox_provider_module.shutdown_sandbox_provider()


def test_explicit_equivalent_redis_ownership_reuses_binding_and_rejects_different_db(
    isolated_project: Path,
    isolated_subagent_capacity,
) -> None:
    """Equivalent explicit Redis URLs and reordered cluster seeds must reuse the active binding, while a different DB rejects."""
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module
    from deerflow.sandbox.sandbox_provider import SandboxConfigBindingError, check_sandbox_config_compatible

    cfg_full = isolated_project / "aio-redis-full.yaml"
    cfg_short = isolated_project / "aio-redis-short.yaml"
    cfg_db1 = isolated_project / "aio-redis-db1.yaml"
    _write_config(
        cfg_full,
        model_name="m-full",
        sandbox={"use": "aio", "ownership": {"type": "redis", "redis_url": "redis://seed.example:6379/0"}},
    )
    _write_config(
        cfg_short,
        model_name="m-short",
        sandbox={"use": "aio", "ownership": {"type": "redis", "redis_url": "redis://seed.example"}},
    )
    _write_config(
        cfg_db1,
        model_name="m-db1",
        sandbox={"use": "aio", "ownership": {"type": "redis", "redis_url": "redis://seed.example:6379/1"}},
    )

    DeerFlowClient(config_path=str(cfg_full))
    binding = sandbox_provider_module.get_active_sandbox_binding()
    assert binding is not None

    # Equivalent explicit URL spelling reuses the active binding through both DeerFlowClient and check_sandbox_config_compatible.
    client_short = DeerFlowClient(config_path=str(cfg_short))
    assert sandbox_provider_module.get_active_sandbox_binding() is binding
    check_sandbox_config_compatible(client_short._app_config.sandbox, app_config=client_short._app_config)

    # Different Redis database (/1 vs /0) must be rejected without mutating active binding or cached config.
    db1_sandbox = {"use": "aio", "ownership": {"type": "redis", "redis_url": "redis://seed.example:6379/1"}}
    with pytest.raises(SandboxConfigBindingError, match="Sandbox configuration conflict"):
        check_sandbox_config_compatible(db1_sandbox)
    with pytest.raises(SandboxConfigBindingError, match="Sandbox configuration conflict"):
        DeerFlowClient(config_path=str(cfg_db1))
    assert sandbox_provider_module.get_active_sandbox_binding() is binding
    assert app_config_module._app_config is not None
    assert app_config_module._app_config.sandbox.ownership is not None
    assert app_config_module._app_config.sandbox.ownership.redis_url == "redis://seed.example"

    # Reordered Redis Cluster seeds with equivalent IPv6 / case spellings also reuse cleanly.
    sandbox_provider_module.reset_sandbox_provider()
    cfg_cluster_a = isolated_project / "aio-cluster-a.yaml"
    cfg_cluster_b = isolated_project / "aio-cluster-b.yaml"
    cfg_cluster_diff = isolated_project / "aio-cluster-diff.yaml"
    _write_config(
        cfg_cluster_a,
        model_name="mc-a",
        sandbox={
            "use": "aio",
            "ownership": {
                "type": "redis",
                "redis_mode": "cluster",
                "redis_url": "redis://seed.example:6379/0",
                "redis_cluster_nodes": ["NodeB.Example:6379", "[0:0:0:0:0:0:0:1]:6380"],
            },
        },
    )
    _write_config(
        cfg_cluster_b,
        model_name="mc-b",
        sandbox={
            "use": "aio",
            "ownership": {
                "type": "redis",
                "redis_mode": "cluster",
                "redis_url": "redis://SEED.EXAMPLE",
                "redis_cluster_nodes": ["[::1]:6380", "nodeb.example:6379"],
            },
        },
    )
    _write_config(
        cfg_cluster_diff,
        model_name="mc-diff",
        sandbox={
            "use": "aio",
            "ownership": {
                "type": "redis",
                "redis_mode": "cluster",
                "redis_url": "redis://seed.example:6379/0",
                "redis_cluster_nodes": ["[::1]:6381", "nodeb.example:6379"],
            },
        },
    )

    DeerFlowClient(config_path=str(cfg_cluster_a))
    cluster_binding = sandbox_provider_module.get_active_sandbox_binding()
    assert cluster_binding is not None
    DeerFlowClient(config_path=str(cfg_cluster_b))
    assert sandbox_provider_module.get_active_sandbox_binding() is cluster_binding
    with pytest.raises(SandboxConfigBindingError):
        DeerFlowClient(config_path=str(cfg_cluster_diff))
    assert sandbox_provider_module.get_active_sandbox_binding() is cluster_binding
