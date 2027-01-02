"""Small install-time test doubles for independent extension packages."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Sequence
from typing import Any, cast

from deerflow_extension_api.capabilities import (
    CapabilityLookup,
    DocumentConverter,
    DocumentConverterRegistry,
    MemoryBackendFactory,
    MemoryBackendRegistry,
    RunEventStoreRegistry,
)
from deerflow_extension_api.contracts import ExtensionRegistry, ExtensionService, RunEventStoreFactory


class _RecordingStores:
    def __init__(self, factories: dict[str, RunEventStoreFactory]) -> None:
        self._factories = factories

    def run_event_store(self, name: str, factory: RunEventStoreFactory) -> bool:
        if name in self._factories:
            raise ValueError(f"Duplicate run-event store name {name!r}")
        self._factories[name] = factory
        return True


class _RecordingConverters:
    def __init__(self, converters: dict[str, tuple[tuple[str, ...], DocumentConverter]]) -> None:
        self._converters = converters

    def document_converter(self, name: str, suffixes: Sequence[str], convert: DocumentConverter) -> None:
        if name in self._converters:
            raise ValueError(f"Duplicate document converter name {name!r}")
        if len(set(suffixes)) != len(suffixes):
            raise ValueError(f"Document converter {name!r} lists a suffix twice")
        taken = {suffix for claimed, _ in self._converters.values() for suffix in claimed}
        if repeated := sorted(taken.intersection(suffixes)):
            raise ValueError(f"Document suffix {repeated[0]!r} already has a converter")
        self._converters[name] = (tuple(suffixes), convert)


def _is_sync_callable(fn: Any) -> bool:
    if not callable(fn):
        return False
    target = fn
    while isinstance(target, functools.partial):
        target = target.func
    if inspect.iscoroutinefunction(target) or inspect.isasyncgenfunction(target):
        return False
    call_attr = getattr(type(target), "__call__", None)
    if inspect.iscoroutinefunction(call_attr) or inspect.isasyncgenfunction(call_attr):
        return False
    return True


class _RecordingMemoryBackends:
    def __init__(self, backends: dict[str, tuple[type[Any], MemoryBackendFactory | None]]) -> None:
        self._backends = backends

    def memory_backend(
        self,
        name: str,
        manager_class: type[Any],
        *,
        factory: MemoryBackendFactory | None = None,
    ) -> None:
        if not isinstance(name, str) or not name:
            raise ValueError(f"Invalid memory backend name: {name!r}")
        if name in self._backends:
            raise ValueError(f"Duplicate memory backend name {name!r}")
        if not isinstance(manager_class, type):
            raise ValueError(f"Memory backend {name!r} needs a class, got {manager_class!r}")
        if factory is not None and not _is_sync_callable(factory):
            raise ValueError(f"Memory backend {name!r} factory needs a synchronous callable")
        self._backends[name] = (manager_class, factory)


class TestRegistry(ExtensionRegistry, CapabilityLookup):
    """Install-time test double for testing ``install()`` wiring.

    Set ``run_event_stores=True`` to record factories and reject duplicate
    names. The default recording handle does not mirror full host validation
    (for example, it accepts reserved built-in names such as ``memory`` on the
    first registration and does not check name syntax), and ``TestRegistry``
    does not invoke factories or replace a ``RunEventStore`` conformance suite
    for store providers. Set ``document_converters=True`` to record converters
    as ``document_converters[name] == (suffixes, convert)`` and reject a repeated
    name or suffix; the suffix syntax and the suffixes a host converts itself
    are not checked, and no converter is called. Set ``memory_backends=True`` to
    record memory backends as ``memory_backends[name] == (manager_class, factory)``
    and reject a duplicate name, non-class ``manager_class``, or non-synchronous
    ``factory``; reserved built-in names and ``MemoryManager`` inheritance are not
    checked, and no factory is called. Use ``provide()`` for a custom
    registration policy.
    Other legacy methods keep the public protocol defaults.
    """

    __test__ = False  # pytest should not collect this helper when imported.

    def __init__(
        self,
        *,
        run_event_stores: bool = False,
        document_converters: bool = False,
        memory_backends: bool = False,
    ) -> None:
        self.services: list[ExtensionService] = []
        self.run_event_store_factories: dict[str, RunEventStoreFactory] = {}
        self.document_converters: dict[str, tuple[tuple[str, ...], DocumentConverter]] = {}
        self.memory_backends: dict[str, tuple[type[Any], MemoryBackendFactory | None]] = {}
        self._capabilities: dict[type, object] = {}
        if run_event_stores:
            self.provide(RunEventStoreRegistry, _RecordingStores(self.run_event_store_factories))
        if document_converters:
            self.provide(DocumentConverterRegistry, _RecordingConverters(self.document_converters))
        if memory_backends:
            self.provide(MemoryBackendRegistry, _RecordingMemoryBackends(self.memory_backends))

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
