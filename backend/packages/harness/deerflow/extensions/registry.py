"""Registration-phase registry and its immutable runtime product.

Extensions only ever see the write-only public ``ExtensionRegistry`` contract.
The concrete host type additionally owns attribution, rollback, and immutable
runtime projection.
"""

from __future__ import annotations

import functools
import inspect
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, cast

from deerflow_extension_api import (
    AgentAssemblyObserver,
    CapabilityLookup,
    ContextCompactionObserver,
    DocumentConverter,
    DocumentConverterRegistry,
    ExtensionData,
    ExtensionService,
    MemoryBackendFactory,
    MemoryBackendRegistry,
    MiddlewareContributor,
    RunEventStoreFactory,
    RunEventStoreRegistry,
    SystemModelCallObserver,
    TaskLifecycleContributor,
)
from deerflow_extension_api import ExtensionRegistry as ExtensionRegistryContract
from deerflow_extension_api.plugins import BrowserAssets, BrowserModule, PluginContribution

from deerflow.constants import (
    BUILTIN_MEMORY_BACKENDS,
    BUILTIN_RUN_EVENT_BACKENDS,
    MEMORY_BACKEND_NAME_PATTERN,
    RUN_EVENTS_BACKEND_PATTERN,
)
from deerflow.extensions.model_access import ModelInvocationScope, ModelInvocationService

_Entry = tuple[str, Any]

_DOCUMENT_CONVERTER_NAME = r"[a-z][a-z0-9_-]{0,63}"
#: What ``Path.suffix.lower()`` can return for a file the converter may take.
_DOCUMENT_SUFFIX = r"\.[a-z0-9][a-z0-9_-]{0,15}"


@dataclass(frozen=True)
class LoadedExtensions:
    """Immutable view consumed at runtime.

    Every entry carries its source string so diagnostics, provenance and
    ordering errors can name the extension responsible.
    """

    app_store: ExtensionData
    middleware_contributors: tuple[tuple[str, MiddlewareContributor], ...] = ()
    task_lifecycle: tuple[tuple[str, TaskLifecycleContributor], ...] = ()
    system_model_observers: tuple[tuple[str, SystemModelCallObserver], ...] = ()
    agent_assembly_observers: tuple[tuple[str, AgentAssemblyObserver], ...] = ()
    # No has_context_compaction_observers precomputed flag: unlike agent-assembly
    # description (a synchronous, per-graph-build cost worth short-circuiting
    # ahead of time), the compaction hook sites test this tuple's own truthiness
    # directly, so a redundant flag would just be another thing to keep in sync.
    # Note "sites", plural: notify_context_compacted is the last of them, and a
    # check there cannot cover work already done by the time it is called --
    # _freeze_compaction_sources runs an O(context-size) hashing pass one frame
    # earlier and has to make the same test itself.
    context_compaction_observers: tuple[tuple[str, ContextCompactionObserver], ...] = ()
    services: tuple[tuple[str, ExtensionService], ...] = ()
    routers: tuple[tuple[str, Any], ...] = ()
    plugins: tuple[tuple[str, PluginContribution], ...] = ()
    knowledge_providers: tuple[tuple[str, tuple[str, Any]], ...] = ()
    workspace_search_providers: tuple[tuple[str, Any], ...] = ()
    run_event_store_factories: tuple[tuple[str, tuple[str, RunEventStoreFactory]], ...] = ()
    #: ``(source, (name, suffixes, convert))``; no suffix appears twice.
    document_converters: tuple[tuple[str, tuple[str, tuple[str, ...], DocumentConverter]], ...] = ()
    #: ``(source, (name, manager_class, factory))``; names are unique and non-built-in.
    memory_backends: tuple[tuple[str, tuple[str, type[Any], MemoryBackendFactory | None]], ...] = ()
    documentation: tuple[tuple[str, dict], ...] = ()

    # Precomputed attributes, not methods: hook sites read one attribute to
    # short-circuit, so the zero-extension path constructs nothing.
    has_middleware_contributors: bool = False
    has_task_lifecycle: bool = False
    has_system_model_observers: bool = False
    has_agent_assembly_observers: bool = False
    needs_task_store: bool = False


class ExtensionRegistry(ExtensionRegistryContract, CapabilityLookup):
    """Mutable, registration-phase only.

    Subclasses the public contract Protocol so the host implementation is
    type-checked against what extensions annotate; the host-only machinery
    below (attribution, discard, mark/rollback_to, build) stays out of the
    contract on purpose.
    """

    def __init__(self) -> None:
        self._middlewares: list[_Entry] = []
        self._task_lifecycle: list[_Entry] = []
        self._system_model_observers: list[_Entry] = []
        self._agent_assembly_observers: list[_Entry] = []
        self._context_compaction_observers: list[_Entry] = []
        self._services: list[_Entry] = []
        self._routers: list[_Entry] = []
        self._plugins: list[_Entry] = []
        self._knowledge_providers: list[_Entry] = []
        self._workspace_search_providers: list[_Entry] = []
        self._run_event_stores: list[_Entry] = []
        self._document_converters: list[_Entry] = []
        self._memory_backends: list[_Entry] = []
        self._current_source: str | None = None
        self._model_access: ModelInvocationScope | None = None

    def capability[T](self, capability_type: type[T]) -> T | None:
        """Offer only explicitly supported registration interfaces."""
        factory = _CAPABILITY_FACTORIES.get(capability_type)
        return cast(T, factory(self)) if factory is not None else None

    @contextmanager
    def attributed_to(self, source: str, *, model_access: ModelInvocationScope | None = None) -> Iterator[None]:
        """Attribute everything registered inside the block to ``source``."""
        previous = self._current_source
        previous_access = self._model_access
        self._current_source = source
        self._model_access = model_access
        try:
            yield
        finally:
            self._current_source = previous
            self._model_access = previous_access

    def _source(self) -> str:
        if self._current_source is None:
            raise RuntimeError("registration must happen inside ExtensionRegistry.attributed_to(...)")
        return self._current_source

    def plugin(self, contribution: PluginContribution) -> bool:
        if not isinstance(contribution, PluginContribution) or contribution.api_version != 1:
            raise ValueError("Unsupported plugin contract")
        if not contribution.frontend and not contribution.backend and not contribution.tools:
            raise ValueError("A plugin must contribute a browser module, backend action or tool")
        from deerflow.extensions.plugin_tools import validate_schema

        tool_names = set()
        for tool in contribution.tools:
            if tool.response_format not in ("content", "content_and_artifact"):
                raise ValueError("Unsupported plugin tool response format")
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", tool.name) or tool.name in tool_names or not tool.description or not inspect.iscoroutinefunction(tool.handler):
                raise ValueError("Model tools require unique names, descriptions and async handlers")
            validate_schema(tool.input_schema, tool=True)
            tool_names.add(tool.name)
        names = set()
        for action in contribution.backend:
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", action.name) or action.name in names or not inspect.iscoroutinefunction(action.handler):
                raise ValueError("Backend actions require unique names and async handlers")
            names.add(action.name)
        if isinstance(contribution.frontend, BrowserAssets):
            from deerflow.extensions.browser_assets import load_browser_assets

            contribution = replace(contribution, frontend=load_browser_assets(contribution.frontend))
        elif isinstance(contribution.frontend, BrowserModule):
            if not contribution.frontend.code or len(contribution.frontend.code.encode()) > 512 * 1024:
                raise ValueError("Browser code must be nonempty and at most 512 KiB")
        elif contribution.frontend is not None:
            raise ValueError("Unsupported browser transport")
        # Validate everything before writing the plugin bucket; loader rollback also
        # covers a later failure elsewhere in this package's install function.
        from deerflow.config.plugin_settings import validate_contribution

        validate_contribution(contribution.settings_contribution())
        if any(item.namespace == contribution.namespace for _, item in self._plugins):
            raise ValueError("Duplicate plugin namespace")
        if contribution.frontend and any(item.frontend and item.frontend.module == contribution.frontend.module for _, item in self._plugins):
            raise ValueError("Duplicate browser module")
        self._plugins.append((self._source(), contribution))
        return True

    def workspace_search(self, provider: Any) -> bool:
        if self._workspace_search_providers:
            raise ValueError("Only one workspace search provider may be installed")
        if not inspect.iscoroutinefunction(getattr(provider, "search", None)):
            raise ValueError("Workspace search requires an async search method")
        self._workspace_search_providers.append((self._source(), provider))
        return True

    def middlewares(self, contributor: MiddlewareContributor) -> None:
        self._middlewares.append((self._source(), contributor))

    def knowledge_provider(self, name: str, provider: Any) -> bool:
        from deerflow.knowledge.providers import validate_provider

        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name) or name in {"ragflow", "lightrag"}:
            raise ValueError("Invalid or reserved knowledge provider name")
        validate_provider(provider)
        if any(existing == name for _, (existing, _) in self._knowledge_providers):
            raise ValueError("Duplicate knowledge provider name")
        self._knowledge_providers.append((self._source(), (name, provider)))
        return True

    def run_event_store(self, name: str, factory: RunEventStoreFactory) -> bool:
        # A rejected name raises so the extension fails to load with a diagnostic:
        # dropping it silently would surface later as "no loaded extension provides it".
        if not isinstance(name, str) or not re.fullmatch(RUN_EVENTS_BACKEND_PATTERN, name) or name in BUILTIN_RUN_EVENT_BACKENDS:
            raise ValueError(f"Invalid or reserved run-event store name: {name!r}")
        for source, (existing, _) in self._run_event_stores:
            if existing == name:
                raise ValueError(f"Duplicate run-event store name {name!r}: already registered by extension {source}")
        self._run_event_stores.append((self._source(), (name, factory)))
        return True

    def _document_converter(self, name: str, suffixes: Sequence[str], convert: DocumentConverter) -> None:
        # Reached only through the DocumentConverterRegistry handle. Every
        # rejection raises, so the extension fails to load with the cause: a
        # dropped converter would surface later as an upload nobody converted.
        from deerflow.utils.file_conversion import CONVERTIBLE_EXTENSIONS

        if not isinstance(name, str) or not re.fullmatch(_DOCUMENT_CONVERTER_NAME, name):
            raise ValueError(f"Invalid document converter name: {name!r}")
        if isinstance(suffixes, str) or not isinstance(suffixes, Sequence) or not suffixes:
            raise ValueError(f"Document converter {name!r} needs a sequence of suffixes such as ['.hwp']")
        claimed = tuple(suffixes)
        for suffix in claimed:
            if not isinstance(suffix, str) or not re.fullmatch(_DOCUMENT_SUFFIX, suffix):
                raise ValueError(f"Invalid document suffix {suffix!r} for converter {name!r}: use a lowercase suffix such as '.hwp'")
            # ``.md`` is the companion a conversion writes, so it is never a source.
            if suffix in CONVERTIBLE_EXTENSIONS or suffix == ".md":
                raise ValueError(f"Document suffix {suffix!r} is converted by DeerFlow itself and cannot be registered by converter {name!r}")
        if len(set(claimed)) != len(claimed):
            raise ValueError(f"Document converter {name!r} lists a suffix twice")
        # A coroutine function would hand its coroutine to the caller as the text.
        if not callable(convert) or inspect.iscoroutinefunction(convert) or inspect.iscoroutinefunction(type(convert).__call__):
            raise ValueError(f"Document converter {name!r} needs a synchronous callable that returns Markdown text")
        for source, (existing, taken, _) in self._document_converters:
            if existing == name:
                raise ValueError(f"Duplicate document converter name {name!r}: already registered by extension {source}")
            # Two converters for one suffix is an error rather than a load-order race.
            if shared := sorted(set(taken).intersection(claimed)):
                raise ValueError(f"Document suffix {shared[0]!r} of converter {name!r} is already converted by {existing!r} from extension {source}")
        self._document_converters.append((self._source(), (name, claimed, convert)))

    def _memory_backend(
        self,
        name: str,
        manager_class: type[Any],
        *,
        factory: MemoryBackendFactory | None = None,
    ) -> None:
        # Reached only through the MemoryBackendRegistry handle. Import
        # MemoryManager lazily so extensions/ stays below agents/ at import time.
        from deerflow.agents.memory.manager import MemoryManager

        if not isinstance(name, str) or not re.fullmatch(MEMORY_BACKEND_NAME_PATTERN, name) or name in BUILTIN_MEMORY_BACKENDS:
            raise ValueError(f"Invalid or reserved memory backend name: {name!r}")
        if not isinstance(manager_class, type) or not issubclass(manager_class, MemoryManager) or inspect.isabstract(manager_class):
            raise ValueError(f"Memory backend {name!r} needs a concrete MemoryManager subclass, got {manager_class!r}")
        search_overridden = manager_class.search is not MemoryManager.search
        if manager_class.supports_search != search_overridden:
            raise ValueError(f"Memory backend {name!r} class {manager_class.__name__}.supports_search={manager_class.supports_search!r} is inconsistent with search()")
        if factory is not None and not _is_sync_callable(factory):
            raise ValueError(f"Memory backend {name!r} factory needs a synchronous callable that returns a {manager_class.__name__} instance")
        for source, (existing, _, _) in self._memory_backends:
            if existing == name:
                raise ValueError(f"Duplicate memory backend name {name!r}: already registered by extension {source}")
        self._memory_backends.append((self._source(), (name, manager_class, factory)))

    def task_lifecycle(self, contributor: TaskLifecycleContributor) -> None:
        self._task_lifecycle.append((self._source(), contributor))

    def system_model_observer(self, observer: SystemModelCallObserver) -> None:
        self._system_model_observers.append((self._source(), observer))

    def agent_assembly_observer(self, observer: AgentAssemblyObserver) -> None:
        self._agent_assembly_observers.append((self._source(), observer))

    def context_compaction_observer(self, observer: ContextCompactionObserver) -> None:
        self._context_compaction_observers.append((self._source(), observer))

    def service(self, service: ExtensionService) -> None:
        if self._model_access is not None:
            service = ModelInvocationService(service, self._model_access)
        self._services.append((self._source(), service))

    def routers(self, routers: Sequence[Any]) -> None:
        source = self._source()
        self._routers.extend((source, router) for router in routers)

    def discard(self, source: str) -> None:
        """Remove every entry registered by ``source``.

        Called when install() raises partway through. A half-registered
        extension is more dangerous than an absent one because the data it
        produces looks complete.

        Note: this matches by source string, so it is unsafe when two specs
        share the same ``use`` with different config — it would remove a
        different, successfully-installed instance's entries too. Callers
        that process one install() at a time should prefer
        ``mark()``/``rollback_to()`` instead.
        """
        for bucket in (
            self._middlewares,
            self._task_lifecycle,
            self._system_model_observers,
            self._agent_assembly_observers,
            self._context_compaction_observers,
            self._services,
            self._routers,
            self._plugins,
            self._knowledge_providers,
            self._workspace_search_providers,
            self._run_event_stores,
            self._document_converters,
            self._memory_backends,
        ):
            bucket[:] = [entry for entry in bucket if entry[0] != source]

    def mark(self) -> tuple[int, ...]:
        """Snapshot bucket lengths so one install() can be undone positionally."""
        return (
            len(self._middlewares),
            len(self._task_lifecycle),
            len(self._system_model_observers),
            len(self._agent_assembly_observers),
            len(self._context_compaction_observers),
            len(self._services),
            len(self._routers),
            len(self._plugins),
            len(self._knowledge_providers),
            len(self._workspace_search_providers),
            len(self._run_event_stores),
            len(self._document_converters),
            len(self._memory_backends),
        )

    def rollback_to(self, mark: tuple[int, ...]) -> None:
        """Undo every registration made since ``mark``.

        Positional rather than source-keyed: two specs may legitimately share
        a ``use`` string with different config, and deleting by source would
        take the other instance's successful registrations with it.
        """
        for bucket, size in zip(
            (
                self._middlewares,
                self._task_lifecycle,
                self._system_model_observers,
                self._agent_assembly_observers,
                self._context_compaction_observers,
                self._services,
                self._routers,
                self._plugins,
                self._knowledge_providers,
                self._workspace_search_providers,
                self._run_event_stores,
                self._document_converters,
                self._memory_backends,
            ),
            mark,
            strict=True,
        ):
            del bucket[size:]

    def build(self) -> LoadedExtensions:
        return LoadedExtensions(
            app_store=ExtensionData("app"),
            middleware_contributors=tuple(self._middlewares),
            task_lifecycle=tuple(self._task_lifecycle),
            system_model_observers=tuple(self._system_model_observers),
            agent_assembly_observers=tuple(self._agent_assembly_observers),
            context_compaction_observers=tuple(self._context_compaction_observers),
            services=tuple(self._services),
            routers=tuple(self._routers),
            plugins=tuple(self._plugins),
            knowledge_providers=tuple(self._knowledge_providers),
            workspace_search_providers=tuple(self._workspace_search_providers),
            run_event_store_factories=tuple(self._run_event_stores),
            document_converters=tuple(self._document_converters),
            memory_backends=tuple(self._memory_backends),
            has_middleware_contributors=bool(self._middlewares),
            has_task_lifecycle=bool(self._task_lifecycle),
            has_system_model_observers=bool(self._system_model_observers),
            has_agent_assembly_observers=bool(self._agent_assembly_observers),
            needs_task_store=bool(self._middlewares or self._task_lifecycle or self._system_model_observers or self._context_compaction_observers),
        )


def _is_sync_callable(fn: Any) -> bool:
    """Return True iff ``fn`` is callable and neither coroutine nor async generator."""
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


@dataclass(frozen=True, slots=True)
class _RunEventStores:
    """Use the active install's attribution and rollback bucket on every call."""

    _registry: ExtensionRegistry

    def run_event_store(self, name: str, factory: RunEventStoreFactory) -> bool:
        return self._registry.run_event_store(name, factory)


@dataclass(frozen=True, slots=True)
class _DocumentConverters:
    """Use the active install's attribution and rollback bucket on every call."""

    _registry: ExtensionRegistry

    def document_converter(self, name: str, suffixes: Sequence[str], convert: DocumentConverter) -> None:
        self._registry._document_converter(name, suffixes, convert)


@dataclass(frozen=True, slots=True)
class _MemoryBackends:
    """Use the active install's attribution and rollback bucket on every call."""

    _registry: ExtensionRegistry

    def memory_backend(
        self,
        name: str,
        manager_class: type[Any],
        *,
        factory: MemoryBackendFactory | None = None,
    ) -> None:
        self._registry._memory_backend(name, manager_class, factory=factory)


_CAPABILITY_FACTORIES: dict[type, Callable[[ExtensionRegistry], object]] = {
    RunEventStoreRegistry: _RunEventStores,
    DocumentConverterRegistry: _DocumentConverters,
    MemoryBackendRegistry: _MemoryBackends,
}


#: Shared empty instance for hosts that load no extensions.
EMPTY_EXTENSIONS = ExtensionRegistry().build()
