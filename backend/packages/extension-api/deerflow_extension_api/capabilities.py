"""Opt-in registration interfaces for use during extension installation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from deerflow_extension_api.contracts import RunEventStoreFactory
from deerflow_extension_api.host_capabilities import HostCapabilityError


@runtime_checkable
class CapabilityLookup(Protocol):
    """Hosts opt in separately so structural ExtensionRegistry implementations keep working."""

    def capability[T](self, capability_type: type[T]) -> T | None:
        """Return the requested registration handle, or None if unavailable."""
        return None


@runtime_checkable
class RunEventStoreRegistry(Protocol):
    """Register named run-event store factories during install()."""

    def run_event_store(self, name: str, factory: RunEventStoreFactory) -> bool:
        """Supporting hosts return True or raise ValueError explaining a rejected name."""
        return False


#: Returns one document as Markdown text and raises when it cannot.
#:
#: Synchronous on purpose: the host calls it from a worker thread, and from a
#: new event loop on some paths, so state shared between calls must not belong
#: to one loop. Calls can overlap. The host cannot stop a running conversion,
#: so the converter limits its own time and memory.
DocumentConverter = Callable[[Path], str]


@runtime_checkable
class DocumentConverterRegistry(Protocol):
    """Register converters for upload formats the host does not read itself."""

    def document_converter(self, name: str, suffixes: Sequence[str], convert: DocumentConverter) -> None:
        """Convert files with these lowercase suffixes (``".hwp"``) to Markdown.

        A supporting host raises ``ValueError`` for a malformed name or suffix,
        a suffix it converts itself, or a name or suffix already registered.
        """
        return None


#: Builds a MemoryManager from a read-only ``backend_config`` mapping, the
#: active ``mode`` keyword (``"middleware"`` or ``"tool"``), and optional
#: host keyword hooks (``callbacks``, ``host_llm_factory``, ...).
#: Types stay stdlib-only so this contract package remains dependency-free.
MemoryBackendFactory = Callable[..., Any]


@runtime_checkable
class MemoryBackendRegistry(Protocol):
    """Register named memory backends selectable as ``memory.manager_class: <name>``."""

    def memory_backend(
        self,
        name: str,
        manager_class: type[Any],
        *,
        factory: MemoryBackendFactory | None = None,
    ) -> None:
        """Register ``manager_class`` under ``name``, optionally built via ``factory``.

        ``manager_class`` is a concrete ``deerflow.agents.memory.MemoryManager``
        subclass; the host reads its class-level policy flags during agent
        assembly and off-loop timeout preparation without constructing an
        instance. When ``factory`` is omitted, the host constructs the backend
        with ``manager_class.from_config``; when provided, the host calls
        ``factory(backend_config, mode=mode, **host_hooks)`` with a read-only
        ``ReadOnlyDict`` view of ``backend_config`` and verifies that the
        returned object is an instance of ``manager_class``.

        During Gateway startup the host resolves ``factory`` (or
        ``manager_class.from_config``) and invokes ``warm()`` before
        ``ExtensionService.start()`` completes, and runs ``shutdown_flush()``
        and ``close()`` on shutdown before ``ExtensionService.stop()``. When
        sharing a co-registered ``ExtensionService``, capture a reference to
        the service object in ``factory`` and read started resources lazily on
        memory operations rather than assuming ``start()`` has already run.

        A supporting host raises ``ValueError`` for a malformed, reserved, or
        duplicate name, a non-``MemoryManager`` or abstract ``manager_class``,
        a ``supports_search`` flag inconsistent with whether ``search()`` is
        overridden, or a ``factory`` that is not a synchronous callable.
        """
        return None


class CapabilityUnavailableError(HostCapabilityError):
    """The extension requires a registration interface the host does not offer."""

    def __init__(self, capability_type: type) -> None:
        super().__init__("CAPABILITY_UNAVAILABLE", f"This extension requires {capability_type.__name__}. Use a host that provides it or disable the extension.")


def lookup_capability[T](registry: object, capability_type: type[T]) -> T | None:
    """Look up a runtime-checkable interface without inferring support from legacy methods."""
    # A legacy registry may have an unrelated data attribute with this name.
    if not isinstance(registry, CapabilityLookup) or not callable(registry.capability):
        return None
    handle = registry.capability(capability_type)
    if handle is not None and not isinstance(handle, capability_type):
        raise TypeError(f"Host returned {type(handle).__name__} for capability {capability_type.__name__}")
    return handle


def require_capability[T](registry: object, capability_type: type[T]) -> T:
    """Fail installation with an actionable diagnostic if a required interface is missing."""
    handle = lookup_capability(registry, capability_type)
    if handle is None:
        raise CapabilityUnavailableError(capability_type)
    return handle
