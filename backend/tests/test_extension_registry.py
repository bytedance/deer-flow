"""Tests for the extension registry and its immutable build product."""

from __future__ import annotations

import functools

import pytest
from deerflow_extension_api import CapabilityLookup, DocumentConverterRegistry, MemoryBackendRegistry, RunEventStoreRegistry, lookup_capability, require_capability

from deerflow.agents.memory.manager import MemoryManager
from deerflow.extensions.registry import EMPTY_EXTENSIONS, ExtensionRegistry


class _DummyMemoryBackend(MemoryManager):
    @classmethod
    def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
        return cls(backend_config=backend_config, mode=mode)

    def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
        return None

    def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
        return ""


class _Contributor:
    def __init__(self, tag: str = "") -> None:
        self.tag = tag


def test_empty_registry_builds_with_all_flags_false():
    loaded = ExtensionRegistry().build()
    assert loaded.has_middleware_contributors is False
    assert loaded.has_task_lifecycle is False
    assert loaded.has_system_model_observers is False
    assert loaded.needs_task_store is False


def test_empty_singleton_matches_an_empty_build():
    assert EMPTY_EXTENSIONS.has_middleware_contributors is False
    assert EMPTY_EXTENSIONS.has_task_lifecycle is False
    assert EMPTY_EXTENSIONS.has_system_model_observers is False
    assert EMPTY_EXTENSIONS.needs_task_store is False


@pytest.mark.parametrize(
    "register",
    [
        lambda registry, contributor: registry.middlewares(contributor),
        lambda registry, contributor: registry.task_lifecycle(contributor),
        lambda registry, contributor: registry.system_model_observer(contributor),
    ],
    ids=["middleware", "task-lifecycle", "system-model-observer"],
)
def test_task_scoped_contributions_require_a_task_store(register):
    registry = ExtensionRegistry()
    with registry.attributed_to("demo:install"):
        register(registry, _Contributor())

    assert registry.build().needs_task_store is True


def test_entries_carry_their_source():
    registry = ExtensionRegistry()
    contributor = _Contributor("mw")
    with registry.attributed_to("demo_ext:install"):
        registry.middlewares(contributor)
    loaded = registry.build()
    assert loaded.middleware_contributors == (("demo_ext:install", contributor),)
    assert loaded.has_middleware_contributors is True


def test_task_lifecycle_entries_are_attributed_and_require_task_storage():
    registry = ExtensionRegistry()
    contributor = _Contributor("lifecycle")
    with registry.attributed_to("lifecycle_ext:install"):
        registry.task_lifecycle(contributor)

    loaded = registry.build()

    assert loaded.task_lifecycle == (("lifecycle_ext:install", contributor),)
    assert loaded.has_task_lifecycle is True
    assert loaded.needs_task_store is True


def test_system_model_observers_are_attributed_and_require_task_storage():
    registry = ExtensionRegistry()
    observer = _Contributor("system-model")
    with registry.attributed_to("observer_ext:install"):
        registry.system_model_observer(observer)

    loaded = registry.build()

    assert loaded.system_model_observers == (("observer_ext:install", observer),)
    assert loaded.has_system_model_observers is True
    assert loaded.needs_task_store is True


def test_services_are_attributed_without_allocating_task_storage():
    registry = ExtensionRegistry()
    service = _Contributor("service")
    with registry.attributed_to("service_ext:install"):
        registry.service(service)

    loaded = registry.build()

    assert loaded.services == (("service_ext:install", service),)
    assert loaded.needs_task_store is False


def test_routers_are_flattened_in_registration_order_without_task_storage():
    registry = ExtensionRegistry()
    first = _Contributor("first-router")
    second = _Contributor("second-router")
    with registry.attributed_to("router_ext:install"):
        registry.routers((first, second))

    loaded = registry.build()

    assert loaded.routers == (
        ("router_ext:install", first),
        ("router_ext:install", second),
    )
    assert loaded.needs_task_store is False


def test_rollback_restores_all_registration_buckets_positionally():
    registry = ExtensionRegistry()
    with registry.attributed_to("keep:install"):
        registry.middlewares(_Contributor("keep"))
    mark = registry.mark()
    with registry.attributed_to("drop:install"):
        registry.middlewares(_Contributor("drop-middleware"))
        registry.task_lifecycle(_Contributor("drop-lifecycle"))
        registry.system_model_observer(_Contributor("drop-observer"))
        registry.service(_Contributor("drop-service"))
        registry.routers((_Contributor("drop-router"),))
        registry.run_event_store("drop-store", lambda cfg: object())
        require_capability(registry, MemoryBackendRegistry).memory_backend("drop-mem", _DummyMemoryBackend)

    registry.rollback_to(mark)
    loaded = registry.build()

    assert [contributor.tag for _, contributor in loaded.middleware_contributors] == ["keep"]
    assert loaded.task_lifecycle == ()
    assert loaded.system_model_observers == ()
    assert loaded.services == ()
    assert loaded.routers == ()
    assert loaded.run_event_store_factories == ()
    assert loaded.memory_backends == ()


def test_registration_order_is_preserved():
    registry = ExtensionRegistry()
    first, second = _Contributor("a"), _Contributor("b")
    with registry.attributed_to("a_ext:install"):
        registry.middlewares(first)
    with registry.attributed_to("b_ext:install"):
        registry.middlewares(second)
    loaded = registry.build()
    assert [source for source, _ in loaded.middleware_contributors] == ["a_ext:install", "b_ext:install"]


def test_discard_removes_every_entry_of_one_source():
    """A partially-registered extension is worse than an absent one: the data
    it produces looks complete but is not."""
    registry = ExtensionRegistry()
    keep, drop = _Contributor("keep"), _Contributor("drop")
    with registry.attributed_to("good:install"):
        registry.middlewares(keep)
        registry.task_lifecycle(keep)
    with registry.attributed_to("bad:install"):
        registry.middlewares(drop)
        registry.system_model_observer(drop)
        registry.service(drop)
        registry.routers((drop,))
        registry.run_event_store("drop-store", lambda cfg: object())
        require_capability(registry, MemoryBackendRegistry).memory_backend("drop-mem", _DummyMemoryBackend)
    registry.discard("bad:install")
    loaded = registry.build()
    assert loaded.middleware_contributors == (("good:install", keep),)
    assert loaded.task_lifecycle == (("good:install", keep),)
    assert loaded.system_model_observers == ()
    assert loaded.services == ()
    assert loaded.routers == ()
    assert loaded.run_event_store_factories == ()
    assert loaded.memory_backends == ()


def test_registering_outside_attributed_to_raises():
    registry = ExtensionRegistry()
    with pytest.raises(RuntimeError, match="attributed_to"):
        registry.middlewares(_Contributor())


def test_build_result_is_frozen():
    loaded = ExtensionRegistry().build()
    with pytest.raises(Exception):
        loaded.middleware_contributors = ()  # type: ignore[misc]


def test_app_store_is_created_at_build_time():
    """The app store must exist before binding so the registration phase and
    the binding phase see the same object."""
    loaded = ExtensionRegistry().build()
    assert loaded.app_store is not None
    assert loaded.app_store.scope_id == "app"


def _factory(cfg):
    return object()


def test_run_event_store_handle_is_scoped_and_uses_the_active_install():
    registry = ExtensionRegistry()
    assert isinstance(registry, CapabilityLookup)
    assert lookup_capability(registry, CapabilityLookup) is None
    stores = lookup_capability(registry, RunEventStoreRegistry)
    assert stores is not None
    assert {name for name in dir(stores) if not name.startswith("_")} == {"run_event_store"}
    with pytest.raises(RuntimeError, match="attributed_to"):
        stores.run_event_store("outside", _factory)

    with registry.attributed_to("ext-a"):
        assert stores.run_event_store("first", _factory) is True
    mark = registry.mark()
    with registry.attributed_to("ext-a"):
        stores.run_event_store("second", _factory)
    registry.rollback_to(mark)
    with registry.attributed_to("ext-b"):
        stores.run_event_store("second", _factory)
    loaded = registry.build()
    assert loaded.run_event_store_factories == (("ext-a", ("first", _factory)), ("ext-b", ("second", _factory)))
    registry.discard("ext-a")
    assert registry.build().run_event_store_factories == (("ext-b", ("second", _factory)),)


@pytest.mark.parametrize("name", ["memory", "bad name"])
def test_run_event_store_handle_explains_rejected_names(name):
    registry = ExtensionRegistry()
    stores = require_capability(registry, RunEventStoreRegistry)
    with registry.attributed_to("ext-a"), pytest.raises(ValueError, match=f"Invalid or reserved.*{name}"):
        stores.run_event_store(name, _factory)
    assert registry.build().run_event_store_factories == ()


def test_run_event_store_registration_collected():
    registry = ExtensionRegistry()
    with registry.attributed_to("ext-a"):
        assert registry.run_event_store("custom", _factory) is True
    built = registry.build()
    assert built.run_event_store_factories == (("ext-a", ("custom", _factory)),)
    assert EMPTY_EXTENSIONS.run_event_store_factories == ()


@pytest.mark.parametrize("name", ["memory", "db", "jsonl"])
def test_run_event_store_rejects_builtin_name(name):
    registry = ExtensionRegistry()
    with registry.attributed_to("ext-a"), pytest.raises(ValueError, match="Invalid or reserved"):
        registry.run_event_store(name, _factory)
    assert registry.build().run_event_store_factories == ()


def test_run_event_store_duplicate_name_raises_naming_the_first_registrant():
    registry = ExtensionRegistry()
    with registry.attributed_to("ext-a"):
        assert registry.run_event_store("custom", _factory) is True
    with registry.attributed_to("ext-b"), pytest.raises(ValueError, match="Duplicate run-event store name 'custom'.*ext-a"):
        require_capability(registry, RunEventStoreRegistry).run_event_store("custom", _factory)
    assert registry.build().run_event_store_factories == (("ext-a", ("custom", _factory)),)


@pytest.mark.parametrize("name", ["", "Custom", "1abc", "_a", "a b", "a" * 65, None, 5])
def test_run_event_store_rejects_bad_name(name):
    registry = ExtensionRegistry()
    with registry.attributed_to("ext-a"), pytest.raises(ValueError, match="Invalid or reserved"):
        registry.run_event_store(name, _factory)
    assert registry.build().run_event_store_factories == ()


def _to_markdown(path):
    return "# converted"


def test_document_converter_handle_is_scoped_and_uses_the_active_install():
    registry = ExtensionRegistry()
    converters = lookup_capability(registry, DocumentConverterRegistry)
    assert converters is not None
    assert {name for name in dir(converters) if not name.startswith("_")} == {"document_converter"}
    # Not part of the baseline registry: only the looked-up handle registers.
    assert not hasattr(registry, "document_converter")
    with pytest.raises(RuntimeError, match="attributed_to"):
        converters.document_converter("outside", [".hwp"], _to_markdown)

    with registry.attributed_to("ext-a"):
        assert converters.document_converter("first", [".hwp", ".hwpx"], _to_markdown) is None
    mark = registry.mark()
    with registry.attributed_to("ext-a"):
        converters.document_converter("second", [".rtf"], _to_markdown)
    registry.rollback_to(mark)
    with registry.attributed_to("ext-b"):
        converters.document_converter("second", [".rtf"], _to_markdown)
    assert registry.build().document_converters == (("ext-a", ("first", (".hwp", ".hwpx"), _to_markdown)), ("ext-b", ("second", (".rtf",), _to_markdown)))
    registry.discard("ext-a")
    assert registry.build().document_converters == (("ext-b", ("second", (".rtf",), _to_markdown)),)
    assert EMPTY_EXTENSIONS.document_converters == ()


async def _async_to_markdown(path):
    return "# converted"


class _AsyncCallable:
    async def __call__(self, path):
        return "# converted"


@pytest.mark.parametrize(
    ("name", "suffixes", "convert", "message"),
    [
        ("Bad Name", [".hwp"], _to_markdown, "Invalid document converter name"),
        (None, [".hwp"], _to_markdown, "Invalid document converter name"),
        ("demo", ".hwp", _to_markdown, "needs a sequence of suffixes"),
        ("demo", [], _to_markdown, "needs a sequence of suffixes"),
        ("demo", ["hwp"], _to_markdown, "Invalid document suffix 'hwp'"),
        ("demo", [".HWP"], _to_markdown, "Invalid document suffix '.HWP'"),
        ("demo", [".tar.gz"], _to_markdown, "Invalid document suffix '.tar.gz'"),
        ("demo", [".hwp", 7], _to_markdown, "Invalid document suffix 7"),
        ("demo", [".hwp", ".pdf"], _to_markdown, r"'\.pdf' is converted by DeerFlow itself"),
        ("demo", [".md"], _to_markdown, r"'\.md' is converted by DeerFlow itself"),
        ("demo", [".hwp", ".hwp"], _to_markdown, "lists a suffix twice"),
        ("demo", [".hwp"], "not callable", "needs a synchronous callable"),
        ("demo", [".hwp"], _async_to_markdown, "needs a synchronous callable"),
        ("demo", [".hwp"], _AsyncCallable(), "needs a synchronous callable"),
    ],
)
def test_document_converter_rejections_name_the_cause_and_register_nothing(name, suffixes, convert, message):
    registry = ExtensionRegistry()
    converters = require_capability(registry, DocumentConverterRegistry)
    with registry.attributed_to("ext-a"), pytest.raises(ValueError, match=message):
        converters.document_converter(name, suffixes, convert)
    assert registry.build().document_converters == ()


def test_document_converter_conflicts_name_the_first_registrant():
    registry = ExtensionRegistry()
    converters = require_capability(registry, DocumentConverterRegistry)
    with registry.attributed_to("ext-a"):
        converters.document_converter("first", [".hwp", ".rtf"], _to_markdown)
    with registry.attributed_to("ext-b"), pytest.raises(ValueError, match="Duplicate document converter name 'first'.*ext-a"):
        converters.document_converter("first", [".odt"], _to_markdown)
    # Load order must not decide which converter takes a suffix.
    with registry.attributed_to("ext-b"), pytest.raises(ValueError, match=r"'\.rtf' of converter 'second' is already converted by 'first' from extension ext-a"):
        converters.document_converter("second", [".odt", ".rtf"], _to_markdown)
    assert [name for _, (name, _, _) in registry.build().document_converters] == ["first"]


class _AbstractMemoryBackend(MemoryManager):
    @classmethod
    def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
        return cls(backend_config=backend_config, mode=mode)

    def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
        return None


class _MismatchedSearchBackend(_DummyMemoryBackend):
    def search(self, query, top_k=5, *, user_id=None, agent_name=None, category=None):
        return []


def _memory_factory(backend_config, *, mode="middleware", **host_hooks):
    return _DummyMemoryBackend(backend_config=dict(backend_config), mode=mode)


async def _async_gen_factory(*args, **kwargs):
    yield None


def test_memory_backend_handle_is_scoped_and_uses_the_active_install():
    registry = ExtensionRegistry()
    backends = lookup_capability(registry, MemoryBackendRegistry)
    assert backends is not None
    assert {name for name in dir(backends) if not name.startswith("_")} == {"memory_backend"}
    # Not part of the baseline registry: only the looked-up handle registers.
    assert not hasattr(registry, "memory_backend")
    with pytest.raises(RuntimeError, match="attributed_to"):
        backends.memory_backend("outside", _DummyMemoryBackend)

    with registry.attributed_to("ext-a"):
        assert backends.memory_backend("first", _DummyMemoryBackend) is None
    mark = registry.mark()
    with registry.attributed_to("ext-a"):
        backends.memory_backend("second", _DummyMemoryBackend, factory=_memory_factory)
    registry.rollback_to(mark)
    with registry.attributed_to("ext-b"):
        backends.memory_backend("second", _DummyMemoryBackend, factory=_memory_factory)
    assert registry.build().memory_backends == (
        ("ext-a", ("first", _DummyMemoryBackend, None)),
        ("ext-b", ("second", _DummyMemoryBackend, _memory_factory)),
    )
    registry.discard("ext-a")
    assert registry.build().memory_backends == (("ext-b", ("second", _DummyMemoryBackend, _memory_factory)),)
    assert EMPTY_EXTENSIONS.memory_backends == ()


@pytest.mark.parametrize(
    ("name", "manager_class", "factory", "message"),
    [
        ("", _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("BadName", _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("1bad", _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("bad.path", _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("a" * 65, _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        (None, _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("deermem", _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("honcho", _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("mem0", _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("noop", _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("openviking", _DummyMemoryBackend, None, "Invalid or reserved memory backend name"),
        ("demo", object, None, "concrete MemoryManager subclass"),
        ("demo", _DummyMemoryBackend(), None, "concrete MemoryManager subclass"),
        ("demo", _AbstractMemoryBackend, None, "concrete MemoryManager subclass"),
        ("demo", _MismatchedSearchBackend, None, "supports_search.*inconsistent"),
        ("demo", _DummyMemoryBackend, "not callable", "synchronous callable"),
        ("demo", _DummyMemoryBackend, _async_to_markdown, "synchronous callable"),
        ("demo", _DummyMemoryBackend, _AsyncCallable(), "synchronous callable"),
        ("demo", _DummyMemoryBackend, functools.partial(_AsyncCallable()), "synchronous callable"),
        ("demo", _DummyMemoryBackend, _async_gen_factory, "synchronous callable"),
    ],
)
def test_memory_backend_rejections_name_the_cause_and_register_nothing(name, manager_class, factory, message):
    registry = ExtensionRegistry()
    backends = require_capability(registry, MemoryBackendRegistry)
    with registry.attributed_to("ext-a"), pytest.raises(ValueError, match=message):
        backends.memory_backend(name, manager_class, factory=factory)
    assert registry.build().memory_backends == ()


def test_memory_backend_duplicate_name_names_the_first_registrant():
    registry = ExtensionRegistry()
    backends = require_capability(registry, MemoryBackendRegistry)
    with registry.attributed_to("ext-a"):
        backends.memory_backend("custom", _DummyMemoryBackend)
    with registry.attributed_to("ext-b"), pytest.raises(ValueError, match="Duplicate memory backend name 'custom'.*ext-a"):
        backends.memory_backend("custom", _DummyMemoryBackend, factory=_memory_factory)
    assert registry.build().memory_backends == (("ext-a", ("custom", _DummyMemoryBackend, None)),)
