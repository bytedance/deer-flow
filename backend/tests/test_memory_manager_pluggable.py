"""Pluggable memory manager: the factory resolves the configured backend.

Covers the drop-in contract end-to-end:
- short name -> registered backend (deermem / noop);
- dotted path (``module.Attr`` and ``module:Attr``) -> the same class;
- unknown value -> raise (fail-fast: a wrong store is a silent data-integrity footgun).

Also pins the noop empty-memory behaviour and the ``hasattr`` capability
probing surface (reload_memory + fact CRUD) that the gateway/client rely on.

Each test resets the singleton + backend cache and sets the config, so they
are independent of order.
"""

from __future__ import annotations

from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest
from pydantic import PrivateAttr

from deerflow.agents.memory import (
    MemoryManager,
    get_memory_manager,
    reset_memory_manager,
)
from deerflow.agents.memory import manager as manager_module
from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem
from deerflow.agents.memory.backends.noop.noop_manager import NoopMemoryManager
from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config


@pytest.fixture(autouse=True)
def _isolate_memory_manager():
    """Reset the singleton + restore config around every test."""
    orig = get_memory_config()
    reset_memory_manager()
    yield
    set_memory_config(orig)
    reset_memory_manager()


@pytest.mark.parametrize(
    "manager_class, expected",
    [
        ("deermem", DeerMem),
        ("noop", NoopMemoryManager),
        ("deerflow.agents.memory.backends.deermem.deer_mem.DeerMem", DeerMem),
        ("deerflow.agents.memory.backends.deermem.deer_mem:DeerMem", DeerMem),
        ("deerflow.agents.memory.backends.noop.noop_manager.NoopMemoryManager", NoopMemoryManager),
        ("deerflow.agents.memory.backends.noop.noop_manager:NoopMemoryManager", NoopMemoryManager),
    ],
)
def test_resolves_configured_backend(manager_class: str, expected: type[MemoryManager]) -> None:
    set_memory_config(MemoryConfig(manager_class=manager_class))
    manager = get_memory_manager()
    assert isinstance(manager, expected)
    # singleton: a second call returns the same instance
    assert get_memory_manager() is manager


def test_unknown_backend_raises_instead_of_falling_back() -> None:
    """An unknown manager_class is a config error: raise, don't silently fall
    back to DeerMem (memory is persistent state -- a wrong store is a silent
    data-integrity footgun)."""
    set_memory_config(MemoryConfig(manager_class="bogus-backend"))
    with pytest.raises(ValueError, match="bogus-backend"):
        get_memory_manager()


def test_noop_runs_with_empty_memory() -> None:
    set_memory_config(MemoryConfig(manager_class="noop"))
    manager = get_memory_manager()
    assert manager.get_context(user_id="u") == ""
    assert manager.search("anything") == []
    assert manager.get_memory(user_id="u") == {"facts": []}
    # writes are no-ops; memory stays empty
    manager.add("t", [], agent_name=None, user_id="u")
    manager.add_nowait("t", [], agent_name=None, user_id="u")
    assert manager.get_memory(user_id="u") == {"facts": []}


def test_tier3_hooks_have_defaults_noop_inherits() -> None:
    """warm/reload/fact CRUD are tier-3 hooks ON the ABC with defaults (no more
    ``hasattr`` probing): noop inherits ``warm``=None (nothing to warm) and
    fact-CRUD/reload raise ``NotImplementedError``. DeerMem overrides the ones
    it supports (covered elsewhere)."""
    set_memory_config(MemoryConfig(manager_class="noop"))
    noop = get_memory_manager()
    assert noop.warm() is None  # inherited default (nothing to warm)
    with pytest.raises(NotImplementedError):
        noop.reload_memory(user_id="u")
    with pytest.raises(NotImplementedError):
        noop.create_fact("x", user_id="u")
    with pytest.raises(NotImplementedError):
        noop.delete_fact("x", user_id="u")
    with pytest.raises(NotImplementedError):
        noop.update_fact("x", user_id="u")
    reset_memory_manager()


def test_deermem_search_works_delete_export_are_stubs() -> None:
    set_memory_config(MemoryConfig(manager_class="deermem"))
    deermem = get_memory_manager()
    # search is implemented (substring match) -- returns a list, does not raise.
    assert isinstance(deermem.search("q", user_id="u"), list)
    # delete_memory / export_memory remain unimplemented stubs this phase.
    with pytest.raises(NotImplementedError):
        deermem.delete_memory(user_id="u")
    with pytest.raises(NotImplementedError):
        deermem.export_memory(user_id="u")


def test_factory_raises_when_storage_path_is_existing_file(tmp_path) -> None:
    """A storage_path that resolves to an existing FILE is a config error: DeerMem
    treats storage_path as a root directory, so a file would make save's mkdir
    raise NotADirectoryError (silent write failure). Fail loud at startup (#1)."""
    file_path = tmp_path / "mem.json"
    file_path.write_text("{}", encoding="utf-8")
    set_memory_config(MemoryConfig(manager_class="deermem", backend_config={"storage_path": str(file_path)}))
    with pytest.raises(ValueError, match="existing file"):
        get_memory_manager()


def test_migration_drops_file_style_legacy_storage_path(caplog) -> None:
    """A legacy top-level storage_path that looks like a file (ends in .json) is
    dropped, not carried verbatim -- DeerMem now treats storage_path as a root
    directory, so carrying 'memory.json' would orphan per-user memory / hit
    NotADirectoryError. Dropping lets the factory inject runtime_home (per-user
    location unchanged). Non-file legacy fields still migrate; empty values are
    skipped silently (#1, #6)."""
    from deerflow.config.memory_config import load_memory_config_from_dict

    with caplog.at_level("WARNING", logger="deerflow.config.memory_config"):
        load_memory_config_from_dict({"storage_path": "memory.json", "max_facts": 50})
    cfg = get_memory_config()
    assert "storage_path" not in cfg.backend_config  # file-style dropped
    assert cfg.backend_config.get("max_facts") == 50  # non-file legacy still migrates
    assert any("looks like a file path" in r.message for r in caplog.records)


def test_empty_storage_path_factory_injects_runtime_home(tmp_path, monkeypatch) -> None:
    """Empty/absent storage_path -> factory injects runtime_home() as the root, so
    per-user memory lands at {runtime_home}/users/{uid}/memory.json (matches
    pre-abstraction per-user location). Pins the zero-config default (reviewer #1)."""
    import deerflow.config.runtime_paths as rp

    monkeypatch.setattr(rp, "runtime_home", lambda: tmp_path)
    set_memory_config(MemoryConfig(manager_class="deermem"))  # no storage_path
    manager = get_memory_manager()
    assert Path(manager._config.storage_path) == tmp_path
    manager.create_fact("hello", user_id="u1", agent_name="test-agent")
    # per-user dir created under the injected runtime_home root
    user_dirs = [p.name for p in (tmp_path / "users").iterdir() if p.is_dir()]
    assert len(user_dirs) == 1


def test_shutdown_flush_has_default_and_noop_is_noop_success() -> None:
    """``shutdown_flush`` is a tier-2 method with a default (True -- backends
    without a buffer have nothing to drain), NOT abstract; noop inherits/overrides
    to True. Only ``add`` / ``get_context`` are tier-1 abstract."""
    assert "add" in MemoryManager.__abstractmethods__
    assert "get_context" in MemoryManager.__abstractmethods__
    assert "shutdown_flush" not in MemoryManager.__abstractmethods__
    reset_memory_manager()
    set_memory_config(MemoryConfig(manager_class="noop"))
    noop = get_memory_manager()
    assert noop.shutdown_flush(1.0) is True
    reset_memory_manager()


def test_deermem_shutdown_flush_delegates_to_queue_flush_sync() -> None:
    """DeerMem.shutdown_flush delegates to its queue's bounded flush_sync,
    forwarding the host-owned timeout budget unchanged."""
    reset_memory_manager()
    set_memory_config(MemoryConfig(manager_class="deermem"))
    deermem = get_memory_manager()
    with patch.object(deermem._queue, "flush_sync", return_value=True) as spy:
        assert deermem.shutdown_flush(7.0) is True
        spy.assert_called_once_with(7.0)
    reset_memory_manager()


def test_deermem_shutdown_flush_drains_a_pending_update() -> None:
    """End-to-end: a pending update sitting in DeerMem's queue is drained
    within the timeout on shutdown_flush (the loss-on-exit bug the ABC method
    fixes). The drain skips inter-item sleep so the budget goes to LLM calls."""
    from deerflow.agents.memory.backends.deermem.deermem.core.queue import ConversationContext

    reset_memory_manager()
    set_memory_config(MemoryConfig(manager_class="deermem"))
    deermem = get_memory_manager()
    # Inject a mock updater so no real LLM call is made; both items "succeed".
    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    deermem._queue._updater = mock_updater
    deermem._queue._items = [ConversationContext(thread_id=f"t{i}", messages=["m"], agent_name="lead_agent") for i in range(3)]
    assert deermem.shutdown_flush(5.0) is True
    assert deermem._queue.pending_count == 0
    assert mock_updater.update_memory.call_count == 3
    reset_memory_manager()


# ── Host model hot-reload ────────────────────────────────────────────────────
# The manager singleton is built once. A deployment can start before any model
# is configured (fresh install, model added later from Settings) or with a model
# entry that does not build (missing provider package, typo in `use`) and must
# not need a Gateway restart before memory extraction works: the host LLM is
# re-armed while the backend has none, mirroring the existing judge refresh.


class _HostLlmRecordingBackend(MemoryManager):
    """Minimal backend that records ``refresh_llm`` calls.

    ``host_model_present`` stands in for the backend's own state: ``False`` means
    it still has no extraction model (a fresh install, or an entry that failed to
    build) and therefore wants the host fallback.
    """

    host_model_present: ClassVar[bool] = False
    _refreshed: list = PrivateAttr(default_factory=list)

    def needs_host_model(self) -> bool:
        return not self.host_model_present

    def add(self, thread_id, messages, *, agent_name=None, user_id=None, trace_id=None) -> None:
        return None

    def get_context(self, user_id, *, agent_name=None, thread_id=None, query=None) -> str:
        return ""

    def refresh_llm(self, llm) -> None:
        self._refreshed.append(llm)

    @classmethod
    def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
        return cls(backend_config=backend_config or {}, mode=mode)


def _model_signature(*names: str) -> tuple[str, ...]:
    """A signature of the same shape ``_model_set_signature()`` produces.

    One digest per model entry, as the real function returns, so a test can move
    the model set without writing a managed catalog.
    """
    return tuple(f"digest-{name}" for name in names)


_SNAPSHOT = object()
"""Stand-in for the merged ``AppConfig`` a patched read hands back."""


@pytest.fixture
def recording_backend():
    set_memory_config(MemoryConfig(manager_class=f"{__name__}:_HostLlmRecordingBackend"))
    return _HostLlmRecordingBackend


class _Catalog:
    def __init__(self):
        self.read = MagicMock()
        self.build = MagicMock(return_value=object())
        self.select()

    def select(self, *names):
        signature = _model_signature(*names)
        self.read.return_value = (_SNAPSHOT, signature)
        return signature


@pytest.fixture
def catalog(monkeypatch, recording_backend):
    catalog = _Catalog()
    monkeypatch.setattr(manager_module, "_read_model_set", catalog.read)
    monkeypatch.setattr(manager_module, "_build_host_llm", catalog.build)
    return catalog


def test_manager_rearms_host_llm_when_the_model_set_appears(catalog):
    manager = get_memory_manager()
    assert manager._refreshed == []
    catalog.select("first")
    assert get_memory_manager() is manager
    catalog.build.assert_called_once_with(_SNAPSHOT)
    assert manager._refreshed == [catalog.build.return_value]


def test_manager_keeps_host_llm_when_the_model_set_is_unchanged(catalog):
    manager = get_memory_manager()
    assert get_memory_manager() is manager
    assert get_memory_manager() is manager
    assert catalog.read.call_count == 2
    catalog.build.assert_not_called()
    assert manager._refreshed == []


def test_manager_does_not_rearm_a_manager_that_started_with_a_model(monkeypatch, catalog):
    monkeypatch.setattr(_HostLlmRecordingBackend, "host_model_present", True)
    catalog.select("first")
    manager = get_memory_manager()
    catalog.select("first", "second")
    assert get_memory_manager() is manager
    assert manager._refreshed == []
    catalog.build.assert_not_called()


@pytest.fixture
def model_clock(monkeypatch):
    from types import SimpleNamespace

    clock = MagicMock(return_value=100.0)
    monkeypatch.setattr(manager_module, "time", SimpleNamespace(monotonic=clock))
    return clock


def test_manager_retries_after_a_failed_host_model_build(catalog, model_clock):
    manager = get_memory_manager()
    signature = catalog.select("first")
    catalog.build.side_effect = RuntimeError("provider package is not installed")
    assert get_memory_manager() is manager
    assert manager._refreshed == []
    assert manager_module._memory_model_armed_signature is None
    assert manager_module._memory_model_failures[signature] == model_clock() + 60
    catalog.build.side_effect = None
    model_clock.return_value += 59
    assert get_memory_manager() is manager
    assert manager._refreshed == []
    assert catalog.build.call_count == 1
    model_clock.return_value += 1
    assert get_memory_manager() is manager
    assert catalog.build.call_count == 2
    assert manager._refreshed == [catalog.build.return_value]


def test_manager_survives_an_unreadable_model_set(catalog, model_clock):
    catalog.read.return_value = None
    manager = get_memory_manager()
    assert get_memory_manager() is manager
    assert manager._refreshed == []
    assert manager_module._memory_model_failures[manager_module._UNREADABLE] == model_clock() + 60


def test_deermem_refresh_llm_reaches_the_update_queue(memory_catalog) -> None:
    """The backend holds the LLM in two places: the manager-facing attribute and
    the queued updater that actually calls it. A refresh must reach both, or the
    first extraction after a model change still raises "no LLM is configured"."""
    manager = get_memory_manager()
    assert manager._llm is None
    assert manager._updater._llm is None

    host_llm = object()
    manager.refresh_llm(host_llm)

    assert manager._llm is host_llm
    assert manager._updater._llm is host_llm


def test_deermem_refresh_llm_ignores_none(memory_catalog) -> None:
    """``None`` must never replace a working client: unlike the judge, where it
    legitimately means "both sides off", a missing extraction model would turn a
    failed rebuild into silently disabled memory."""
    manager = get_memory_manager()

    host_llm = object()
    manager.refresh_llm(host_llm)
    manager.refresh_llm(None)

    assert manager._llm is host_llm
    assert manager._updater._llm is host_llm


def test_deermem_refresh_llm_keeps_an_explicitly_configured_model(memory_catalog) -> None:
    """``memory.backend_config.model`` wins over the host default: the operator's
    choice must not be replaced by the zero-config fallback on a reload."""
    from types import SimpleNamespace

    manager = get_memory_manager()

    first = object()
    manager.refresh_llm(first)
    assert manager._llm is first

    manager._config.model = SimpleNamespace(model="gpt-4o")
    manager.refresh_llm(object())

    assert manager._llm is first
    assert manager._updater._llm is first


def test_model_set_signature_tracks_names_and_credentials(monkeypatch) -> None:
    """The signature must move when models are added or their connection details
    change, and stay put otherwise -- it is the only trigger for the refresh."""
    from types import SimpleNamespace

    from deerflow.config.model_config import ModelConfig

    def _model(name: str, key: str, *, base_url: str | None = None) -> ModelConfig:
        settings = {"base_url": base_url} if base_url else {}
        return ModelConfig(name=name, use="langchain_openai:ChatOpenAI", model="m", api_key=key, **settings)

    def _config(*models):
        return SimpleNamespace(models=list(models))

    monkeypatch.setattr("deerflow.config.get_app_config", lambda **kwargs: _config())
    empty = manager_module._read_model_set()[1]
    assert empty == ()

    monkeypatch.setattr("deerflow.config.get_app_config", lambda **kwargs: _config(_model("deepseek-chat", "sk-one")))
    configured = manager_module._read_model_set()[1]
    assert configured != empty
    assert len(configured) == 1

    monkeypatch.setattr("deerflow.config.get_app_config", lambda **kwargs: _config(_model("deepseek-chat", "sk-two")))
    rotated = manager_module._read_model_set()[1]
    assert rotated != configured
    assert "sk-one" not in "".join(rotated), "the raw credential must never enter the signature"

    monkeypatch.setattr("deerflow.config.get_app_config", lambda **kwargs: _config(_model("other-model", "sk-two")))
    assert manager_module._read_model_set()[1] != rotated


def test_model_set_signature_tracks_an_endpoint_edit(monkeypatch) -> None:
    """``base_url`` is the endpoint key the factory actually forwards for the
    documented OpenAI-compatible providers, while ``api_base`` is canonical only
    for classes that declare it. An endpoint edit must invalidate the signature,
    or an in-flight build installs the retired endpoint and closes the gate."""
    from types import SimpleNamespace

    from deerflow.config.model_config import ModelConfig

    def _signature(base_url: str) -> tuple[str, ...] | None:
        model = ModelConfig(name="a", use="langchain_openai:ChatOpenAI", model="m", base_url=base_url, api_key="sk")
        monkeypatch.setattr("deerflow.config.get_app_config", lambda **kwargs: SimpleNamespace(models=[model]))
        return manager_module._read_model_set()[1]

    first = _signature("https://one.example/v1")
    assert first
    assert _signature("https://two.example/v1") != first
    assert _signature("https://one.example/v1") == first


def test_the_model_set_read_is_none_when_the_config_cannot_be_read(monkeypatch) -> None:
    """``get_app_config`` can raise (a managed catalog that cannot be decrypted).
    The read is a best-effort cache key, so it degrades to ``None`` instead of
    taking memory down with it."""

    def _unreadable(**kwargs):
        raise ValueError("cannot decrypt the managed model catalog")

    monkeypatch.setattr("deerflow.config.get_app_config", _unreadable)

    assert manager_module._read_model_set() is None


def test_manager_does_not_arm_on_a_build_that_yields_no_client(catalog):
    manager = get_memory_manager()
    catalog.select("first")
    catalog.build.return_value = None
    assert get_memory_manager() is manager
    assert manager._refreshed == []
    assert manager_module._memory_model_armed_signature is None
    catalog.build.assert_called_once()


def test_manager_rearms_when_startup_had_a_model_that_could_not_build(memory_catalog, model_clock, extraction_requests):
    model = {"name": "broken", "model": "gpt-4o-mini", "use": "missing_provider:ChatModel", "api_key": "test", "base_url": "https://general.invalid/v1"}
    memory_catalog(models=[model])
    manager = get_memory_manager()
    assert isinstance(manager, DeerMem)
    assert manager._llm is manager._updater._llm is None
    signature = manager_module._read_model_set()[1]
    assert manager_module._memory_model_failures[signature] == model_clock() + 60
    memory_catalog(models=[{**model, "use": "langchain_openai:ChatOpenAI"}])
    assert get_memory_manager() is manager
    assert manager._llm is not None
    assert manager._updater._llm is manager._llm
    _queue_extraction(manager)
    assert extraction_requests == [("general.invalid", "gpt-4o-mini")]


def test_a_changed_model_set_retries_inside_the_failure_window(catalog, model_clock):
    first = catalog.select("first")
    catalog.build.side_effect = [None, "client"]
    manager = get_memory_manager()
    assert get_memory_manager() is manager
    assert manager_module._memory_model_failures[first] == model_clock() + 60
    assert get_memory_manager() is manager
    assert manager._refreshed == []
    assert catalog.build.call_count == 1
    catalog.select("second")
    assert get_memory_manager() is manager
    assert catalog.build.call_count == 2
    assert manager._refreshed == ["client"]
    assert manager_module._memory_model_failures == {}


def test_a_failed_model_set_keeps_its_window_across_a_different_failure(catalog, model_clock):
    catalog.build.return_value = None
    catalog.select("first")
    manager = get_memory_manager()
    for name, count in [("first", 1), ("first", 1), ("second", 2), ("first", 2)]:
        catalog.select(name)
        assert get_memory_manager() is manager
        assert catalog.build.call_count == count
    assert manager._refreshed == []


@contextmanager
def _worker(fn):
    result = Future()

    def run():
        try:
            result.set_result(fn())
        except BaseException as exc:
            result.set_exception(exc)

    thread = Thread(target=run, daemon=True)
    thread.start()
    try:
        yield result
    finally:
        thread.join(10)
        assert not thread.is_alive(), "worker did not finish"
    result.result()


@contextmanager
def _paused_lookup(hook="_build_host_llm"):
    """Pause the first lookup after the hook returns, leaving competing calls free."""
    original = getattr(manager_module, hook)
    paused, release = Event(), Event()

    def pause_first(*args, **kwargs):
        value = original(*args, **kwargs)
        if not paused.is_set():
            paused.set()
            assert release.wait(10), "lookup never released"
        return value

    with patch.object(manager_module, hook, pause_first), _worker(get_memory_manager) as result:
        try:
            assert paused.wait(5), "lookup did not reach hook"
            yield result
        finally:
            release.set()


def test_a_stale_build_does_not_land_after_a_config_change(catalog):
    catalog.select("first")
    manager = get_memory_manager()
    with _paused_lookup() as result:
        catalog.select("second")
    assert result.result() is manager
    assert manager._refreshed == []
    assert manager_module._memory_model_armed_signature is None


def test_a_later_lookup_cannot_reopen_the_one_time_rearm(monkeypatch, catalog):
    catalog.select("a")
    manager = get_memory_manager()
    monkeypatch.setattr(type(manager), "needs_host_model", lambda self: not self._refreshed)
    catalog.build.side_effect = ["client-a", "client-b"]
    with _paused_lookup() as result:
        signature_b = catalog.select("b")
        assert get_memory_manager() is manager
        assert manager._refreshed == ["client-b"]
        catalog.select("a")
    assert result.result() is manager
    assert manager._refreshed == ["client-b"]
    assert manager_module._memory_model_armed_signature == signature_b


def test_two_threads_arm_the_same_model_set_once(catalog):
    catalog.select("shared")
    manager = get_memory_manager()
    catalog.build.side_effect = ["slow", "fast"]
    with _paused_lookup() as result:
        assert get_memory_manager() is manager
    assert result.result() is manager
    assert catalog.build.call_count == 2
    assert manager._refreshed == ["fast"]


def test_a_backend_that_owns_its_model_never_reads_the_merged_config(monkeypatch, catalog):
    monkeypatch.setattr(_HostLlmRecordingBackend, "host_model_present", True)
    manager = get_memory_manager()
    assert get_memory_manager() is manager
    catalog.read.assert_not_called()
    assert manager_module._memory_model_armed_signature == ()


def test_a_build_for_a_retired_manager_is_not_published(catalog, model_clock):
    catalog.select("first")
    manager = get_memory_manager()
    catalog.build.side_effect = ["retired", None, "live"]
    with _paused_lookup() as result:
        reset_memory_manager()
        replacement = get_memory_manager()
    assert result.result() is replacement
    assert manager._refreshed == []
    assert manager_module._memory_model_armed_signature is None
    model_clock.return_value += 60
    assert get_memory_manager() is replacement
    assert replacement._refreshed == ["live"]
    assert catalog.build.call_count == 3


def test_an_unreadable_model_set_is_not_reread_inside_the_retry_window(catalog, model_clock):
    catalog.read.return_value = None
    manager = get_memory_manager()
    assert get_memory_manager() is manager
    assert get_memory_manager() is manager
    catalog.read.assert_called_once()


def test_the_client_is_built_from_the_snapshot_that_was_digested(monkeypatch, recording_backend) -> None:
    """The digest and the client must describe the same catalog.

    Reading the config twice lets an edit land in between: a catalog that goes
    A -> B -> A makes the revalidation compare A's digest against A's config and
    accept a client built from B -- both look current, so nothing notices.
    """
    from types import SimpleNamespace

    from deerflow.config.model_config import ModelConfig

    snapshot = SimpleNamespace(models=[ModelConfig(name="a", use="langchain_openai:ChatOpenAI", model="m", api_key="sk")])
    monkeypatch.setattr("deerflow.config.get_app_config", lambda **kwargs: snapshot)

    handed: list = []

    def _build(app_config=None):
        handed.append(app_config)
        return object()

    monkeypatch.setattr(manager_module, "_build_host_llm", _build)
    manager = get_memory_manager()
    # The first lookup builds the singleton; the next one is what re-arms it.
    assert get_memory_manager() is manager

    assert handed == [snapshot], "the build must receive the config the digest was computed from"
    assert len(manager._refreshed) == 1
    assert manager_module._memory_model_armed_signature == manager_module._model_set_signature(snapshot)


def test_build_host_llm_forwards_the_snapshot_to_the_factory(monkeypatch) -> None:
    """The refresh hands the digested snapshot to the builder, but the builder
    must hand that same object to the factory.

    Every other case stubs ``_build_host_llm``, so dropping ``app_config`` there
    would keep them green while an A -> B -> A catalog installs B's client under
    A's digest again.
    """
    import deerflow.models as models_module

    seen: list = []
    monkeypatch.setattr(models_module, "create_chat_model", lambda **kwargs: seen.append(kwargs) or object())
    snapshot = object()

    manager_module._build_host_llm(snapshot)

    assert seen == [{"name": None, "app_config": snapshot}]


def test_a_retired_manager_cannot_publish_a_failure_deadline(monkeypatch, recording_backend) -> None:
    """A read begun before ``reset_memory_manager()`` can fail only after the
    replacement exists. Recording that deadline would make the replacement skip
    an already readable catalog for a full window, so failures are scoped to the
    manager that produced them -- the same identity check the install path has."""
    from types import SimpleNamespace

    from deerflow.config.model_config import ModelConfig

    readable = {"value": False}

    def _config(**kwargs):
        if not readable["value"]:
            raise ValueError("cannot decrypt the managed model catalog")
        return SimpleNamespace(models=[ModelConfig(name="a", use="langchain_openai:ChatOpenAI", model="m", api_key="sk")])

    monkeypatch.setattr("deerflow.config.get_app_config", _config)
    stale = get_memory_manager()

    reset_memory_manager()
    replacement = get_memory_manager()
    assert replacement is not stale

    # The retired backend's read finishes only now, and it failed.
    manager_module._refresh_llm_for_reloaded_models(stale)
    assert manager_module._memory_model_failures == {}, "a retired backend's failure must die with it"

    # The replacement sees a readable catalog and arms immediately instead of
    # inheriting the retired backend's window.
    readable["value"] = True
    host_llm = object()
    monkeypatch.setattr(manager_module, "_build_host_llm", lambda app_config=None: host_llm)
    assert get_memory_manager() is replacement
    assert replacement._refreshed == [host_llm]


def test_a_reset_during_the_judge_refresh_does_not_break_the_re_arm_lookup(catalog):
    catalog.select("first")
    manager = get_memory_manager()
    with _paused_lookup("_refresh_judge_for_reloaded_config") as result:
        with _worker(reset_memory_manager) as reset:
            reset.result(timeout=5)
    replacement = result.result()
    assert replacement is not manager
    assert manager._refreshed == []
    assert get_memory_manager() is replacement
    assert replacement._refreshed == [catalog.build.return_value]


def test_a_reset_storm_stops_retrying_the_lookup(monkeypatch, caplog, catalog):
    import logging

    catalog.select("first")
    host_llm = catalog.build.return_value
    get_memory_manager()

    # Twice the budget: every attempt still loses (an unbounded retry would need
    # more resets than this), and the fake stops on its own past it.
    storm_limit = manager_module._LOOKUP_REFRESH_ATTEMPTS * 2
    refreshes: list = []
    original = manager_module._refresh_judge_for_reloaded_config

    def _resetting_refresh(manager_arg):
        refreshes.append(manager_arg)
        if len(refreshes) > storm_limit:
            return
        # What a concurrent ``reset_memory_manager()`` publishes, minus its
        # ``_manager_lock`` acquisition: this test must fail, not deadlock, if
        # the lookup ever starts holding that lock across the refresh.
        manager_module._memory_manager = _HostLlmRecordingBackend(backend_config={}, mode="middleware")
        manager_module._memory_judge_signature = None
        manager_module._memory_model_armed_signature = None

    monkeypatch.setattr(manager_module, "_refresh_judge_for_reloaded_config", _resetting_refresh)

    with caplog.at_level(logging.WARNING, logger="deerflow.agents.memory.manager"), _worker(get_memory_manager) as result:
        settled = result.result(timeout=5)
    budget = manager_module._LOOKUP_REFRESH_ATTEMPTS
    assert budget == 3, "raise the retry budget deliberately: this test and its storm_limit track it"
    assert len(refreshes) == budget, f"the lookup retried {len(refreshes)} times against a budget of {budget}"
    assert any("kept being reset" in record.getMessage() for record in caplog.records)

    assert settled is manager_module._memory_manager
    # The exhausted path serves what it has: no client, gate still open.
    assert settled._refreshed == []
    assert manager_module._memory_model_armed_signature is None

    # The storm is over, so the next lookup finishes the refresh this one lost.
    monkeypatch.setattr(manager_module, "_refresh_judge_for_reloaded_config", original)
    assert get_memory_manager() is settled
    assert settled._refreshed == [host_llm]


def test_unreadable_revalidation_delays_the_next_build(catalog, model_clock):
    manager = get_memory_manager()
    catalog.select("shared")
    snapshot = catalog.read.return_value
    catalog.read.side_effect = [snapshot, None, snapshot, snapshot]
    get_memory_manager()
    assert manager._refreshed == []
    model_clock.return_value += 59
    get_memory_manager()
    assert catalog.read.call_count == 2
    catalog.build.assert_called_once_with(_SNAPSHOT)
    model_clock.return_value += 1
    get_memory_manager()
    assert catalog.read.call_count == 4
    assert catalog.build.call_count == 2
    assert manager._refreshed == [catalog.build.return_value]


@pytest.fixture
def memory_catalog(tmp_path, monkeypatch, isolated_extensions_config):
    """Exercise YAML reload and the real Settings catalog in an isolated home."""
    import json

    from deerflow.config.app_config import reload_app_config, reset_app_config

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(path))

    def write(*, models=(), **backend_config):
        data = {"sandbox": {"use": "test"}, "models": list(models), "memory": {"backend_config": backend_config}}
        path.write_text(json.dumps(data), encoding="utf-8", newline="\n")

    write()
    try:
        reload_app_config(str(path))
        yield write
    finally:
        reset_app_config()


@pytest.fixture
def extraction_requests(monkeypatch):
    import json

    import httpx

    requests = []
    fact = {"content": "User prefers dark mode", "category": "preference", "confidence": 0.9, "scope": "user", "durability": "durable", "authority": "descriptive"}

    def respond(transport, request):
        requests.append((request.url.host, json.loads(request.content)["model"]))
        update = {"user": {}, "history": {}, "newFacts": [fact], "factsToRemove": []}
        message = {"role": "assistant", "content": json.dumps(update)}
        choice = {"index": 0, "message": message, "finish_reason": "stop"}
        return httpx.Response(200, json={"id": "chatcmpl-test", "object": "chat.completion", "created": 1, "model": "gpt-4o-mini", "choices": [choice]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    return requests


def _queue_extraction(manager):
    from langchain_core.messages import AIMessage, HumanMessage

    manager.add("recovery", [HumanMessage(content="Remember that I always prefer dark mode."), AIMessage(content="I will remember that.")])
    assert manager.shutdown_flush(5.0)


def _save_general_model():
    from deerflow.config.managed_models import ManagedModel, ManagedModelStore

    model = ManagedModel(name="general", model="gpt-4o-mini", api_key="test", base_url="https://general.invalid/v1")
    return ManagedModelStore().save(model, expected_revision=None)


def test_deermem_extracts_after_first_host_model_is_added(memory_catalog, extraction_requests) -> None:
    manager = get_memory_manager()
    assert isinstance(manager, DeerMem)
    assert manager._llm is None
    _save_general_model()
    assert get_memory_manager() is manager
    _queue_extraction(manager)
    assert extraction_requests == [("general.invalid", "gpt-4o-mini")]
    assert "User prefers dark mode" in [item["content"] for item in manager.get_memory()["facts"]]


@pytest.mark.parametrize("during_build", [False, True])
def test_dedicated_model_blocks_general_fallback_on_reload(memory_catalog, extraction_requests, during_build) -> None:
    from deerflow.models import create_chat_model

    manager = get_memory_manager()
    _save_general_model()
    dedicated = {"provider": "openai", "model": "memory-only", "api_key": "test", "base_url": "https://memory.invalid/v1"}

    def build(*args, **kwargs):
        client = create_chat_model(*args, **kwargs)
        if during_build:
            memory_catalog(model=dedicated)
        return client

    if not during_build:
        memory_catalog(model=dedicated)
    with patch("deerflow.models.create_chat_model", side_effect=build) as calls:
        assert get_memory_manager() is manager
        assert calls.call_count == int(during_build)
    assert get_memory_config().backend_config["model"] == dedicated
    _queue_extraction(manager)
    assert extraction_requests == []
    assert manager._llm is manager._updater._llm is None


def test_explicit_null_host_llm_survives_repeated_lookups(memory_catalog, extraction_requests) -> None:
    _save_general_model()
    memory_catalog(host_llm=None)
    manager = get_memory_manager()
    assert manager._llm is manager._updater._llm is None
    assert get_memory_manager() is manager
    _queue_extraction(manager)
    assert extraction_requests == []
    assert manager._llm is manager._updater._llm is None


@pytest.mark.parametrize("cold_start", [False, True])
@pytest.mark.parametrize("during_build", [False, True])
def test_runtime_snapshot_cannot_restore_disabled_model(memory_catalog, extraction_requests, cold_start, during_build) -> None:
    from deerflow.config.app_config import get_app_config, pop_current_app_config, push_current_app_config
    from deerflow.config.managed_models import ManagedModelStore
    from deerflow.models import create_chat_model

    if not cold_start:
        get_memory_manager()
    saved = _save_general_model()
    snapshot = get_app_config()
    assert snapshot.models[0].name == saved.name

    def disable():
        ManagedModelStore().save(saved.model_copy(update={"enabled": False}), expected_revision=saved.revision)

    def build(*args, **kwargs):
        client = create_chat_model(*args, **kwargs)
        if during_build:
            disable()
        return client

    if not during_build:
        disable()
    push_current_app_config(snapshot)
    try:
        with patch("deerflow.models.create_chat_model", side_effect=build) as calls:
            manager = get_memory_manager()
            assert calls.call_count == int(during_build)
    finally:
        pop_current_app_config()
    assert not get_app_config().models
    _queue_extraction(manager)
    assert extraction_requests == []
    assert manager._llm is manager._updater._llm is None


@pytest.mark.parametrize("cold_start", [False, True])
def test_judge_refresh_respects_unreadable_catalog_cooldown(memory_catalog, model_clock, monkeypatch, cold_start) -> None:
    from deerflow.config.managed_models import ManagedModelStore

    if not cold_start:
        get_memory_manager()
    _save_general_model()
    store = ManagedModelStore()
    original = store.path.read_bytes()
    store.path.write_bytes(b"unreadable")
    reads = []
    real_list = ManagedModelStore.list

    def count_reads(self):
        reads.append(self.path)
        return real_list(self)

    monkeypatch.setattr(ManagedModelStore, "list", count_reads)
    manager = get_memory_manager()
    for _ in range(2):
        assert get_memory_manager() is manager
    assert reads == [store.path]
    store.path.write_bytes(original)
    model_clock.return_value += 60
    assert get_memory_manager() is manager
    assert manager._llm is not None


def test_initial_build_failure_starts_cooldown(memory_catalog, model_clock) -> None:
    from deerflow.models import create_chat_model

    model = {"name": "broken", "model": "gpt-4o-mini", "use": "missing_provider:ChatModel", "api_key": "test", "base_url": "https://general.invalid/v1"}
    memory_catalog(models=[model])
    with patch("deerflow.models.create_chat_model", wraps=create_chat_model) as builds:
        manager = get_memory_manager()
        assert manager._llm is None
        assert get_memory_manager() is manager
        model_clock.return_value += 59
        assert get_memory_manager() is manager
        assert builds.call_count == 1
        model_clock.return_value += 1
        assert get_memory_manager() is manager
        assert builds.call_count == 2
        memory_catalog(models=[{**model, "use": "langchain_openai:ChatOpenAI"}])
        assert get_memory_manager() is manager
        assert builds.call_count == 3
        assert manager._llm is not None


@pytest.mark.parametrize("position", [0, 1])
def test_injected_http_client_preserves_extraction(memory_catalog, extraction_requests, position):
    import httpx

    from deerflow.config.app_config import AppConfig, set_app_config

    models = [dict(name=name, use="langchain_openai:ChatOpenAI", model="gpt-4o-mini", api_key="test", base_url=f"https://{name}.invalid/v1") for name in ("general", "unused")]
    with httpx.Client() as client:
        models[position]["http_client"] = client
        set_app_config(AppConfig(sandbox={"use": "test"}, models=models))
        manager = get_memory_manager()
        _queue_extraction(manager)
        assert extraction_requests == [("general.invalid", "gpt-4o-mini")]
        assert "User prefers dark mode" in [item["content"] for item in manager.get_memory()["facts"]]


def test_opaque_options_use_identity_without_rendering_contents():
    from deerflow.config.app_config import AppConfig

    class PrivateOption:
        def __repr__(self):
            raise AssertionError("provider option must not be rendered")

    def signature(option):
        model = dict(name="host", use="langchain_openai:ChatOpenAI", model="m", http_client=option)
        return manager_module._model_set_signature(AppConfig(sandbox={"use": "test"}, models=[model]))

    client = PrivateOption()
    assert signature(client) == signature(client)
    assert signature(client) != signature(PrivateOption())
