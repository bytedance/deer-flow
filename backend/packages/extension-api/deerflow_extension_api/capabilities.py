"""Opt-in registration interfaces for use during extension installation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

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
