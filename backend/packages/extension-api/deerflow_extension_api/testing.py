"""Small install-time test doubles for independent extension packages."""

from __future__ import annotations

from typing import cast

from deerflow_extension_api.capabilities import CapabilityLookup, RunEventStoreRegistry
from deerflow_extension_api.contracts import ExtensionRegistry, ExtensionService, RunEventStoreFactory


class _RecordingStores:
    def __init__(self, factories: dict[str, RunEventStoreFactory]) -> None:
        self._factories = factories

    def run_event_store(self, name: str, factory: RunEventStoreFactory) -> bool:
        if name in self._factories:
            raise ValueError(f"Duplicate run-event store name {name!r}")
        self._factories[name] = factory
        return True


class TestRegistry(ExtensionRegistry, CapabilityLookup):
    """Install-time test double for testing ``install()`` wiring.

    Set ``run_event_stores=True`` to record factories and reject duplicate
    names. The default recording handle does not mirror full host validation
    (for example, it accepts reserved built-in names such as ``memory`` on the
    first registration and does not check name syntax), and ``TestRegistry``
    does not invoke factories or replace a ``RunEventStore`` conformance suite
    for store providers. Use ``provide()`` for a custom registration policy.
    Other legacy methods keep the public protocol defaults.
    """

    __test__ = False  # pytest should not collect this helper when imported.

    def __init__(self, *, run_event_stores: bool = False) -> None:
        self.services: list[ExtensionService] = []
        self.run_event_store_factories: dict[str, RunEventStoreFactory] = {}
        self._capabilities: dict[type, object] = {}
        if run_event_stores:
            self.provide(RunEventStoreRegistry, _RecordingStores(self.run_event_store_factories))

    def provide[T](self, capability_type: type[T], handle: T) -> None:
        """Offer a test implementation under its exact capability type."""
        if not isinstance(handle, capability_type):
            raise TypeError(f"Expected a {capability_type.__name__} handle, got {type(handle).__name__}")
        self._capabilities[capability_type] = handle

    def capability[T](self, capability_type: type[T]) -> T | None:
        return cast(T | None, self._capabilities.get(capability_type))

    def run_event_store(self, name: str, factory: RunEventStoreFactory) -> bool:
        stores = self.capability(RunEventStoreRegistry)
        return False if stores is None else stores.run_event_store(name, factory)

    def service(self, service: ExtensionService) -> None:
        self.services.append(service)
