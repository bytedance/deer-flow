"""Tests for the extension registry and its immutable build product."""

from __future__ import annotations

import pytest
from deerflow_extension_api import CapabilityLookup, RunEventStoreRegistry, lookup_capability, require_capability

from deerflow.extensions.registry import EMPTY_EXTENSIONS, ExtensionRegistry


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

    registry.rollback_to(mark)
    loaded = registry.build()

    assert [contributor.tag for _, contributor in loaded.middleware_contributors] == ["keep"]
    assert loaded.task_lifecycle == ()
    assert loaded.system_model_observers == ()
    assert loaded.services == ()
    assert loaded.routers == ()
    assert loaded.run_event_store_factories == ()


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
    registry.discard("bad:install")
    loaded = registry.build()
    assert loaded.middleware_contributors == (("good:install", keep),)
    assert loaded.task_lifecycle == (("good:install", keep),)
    assert loaded.system_model_observers == ()
    assert loaded.services == ()
    assert loaded.routers == ()
    assert loaded.run_event_store_factories == ()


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
