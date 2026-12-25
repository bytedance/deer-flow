"""Read-only, deeply frozen, zero-I/O provider configuration view."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

_MAX_FREEZE_DEPTH = 64


def _freeze_value(value: Any, *, _seen: set[int] | None = None, _depth: int = 0) -> Any:
    if isinstance(value, Mapping):
        if _depth > _MAX_FREEZE_DEPTH:
            raise ValueError(f"SandboxProviderConfigView option nesting exceeds maximum depth ({_MAX_FREEZE_DEPTH}).")
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            raise ValueError("SandboxProviderConfigView options must not contain circular references.")
        seen.add(obj_id)
        try:
            frozen_items: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise TypeError("SandboxProviderConfigView option mapping keys must be strings.")
                frozen_items[key] = _freeze_value(item, _seen=seen, _depth=_depth + 1)
            return MappingProxyType(frozen_items)
        finally:
            seen.discard(obj_id)
    if isinstance(value, (list, tuple)):
        if _depth > _MAX_FREEZE_DEPTH:
            raise ValueError(f"SandboxProviderConfigView option nesting exceeds maximum depth ({_MAX_FREEZE_DEPTH}).")
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            raise ValueError("SandboxProviderConfigView options must not contain circular references.")
        seen.add(obj_id)
        try:
            return tuple(_freeze_value(item, _seen=seen, _depth=_depth + 1) for item in value)
        finally:
            seen.discard(obj_id)
    if isinstance(value, (set, frozenset)):
        if _depth > _MAX_FREEZE_DEPTH:
            raise ValueError(f"SandboxProviderConfigView option nesting exceeds maximum depth ({_MAX_FREEZE_DEPTH}).")
        return frozenset(_freeze_value(item, _seen=_seen, _depth=_depth + 1) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class SandboxProviderConfigView:
    """Narrow, deeply frozen, hashable view of the active sandbox provider binding.

    Exposes only provider-relevant fields (``provider_id``, ``factory_path``,
    deeply read-only ``options``, and ``config_fingerprint``) without
    host-control-plane ``capabilities`` or disk I/O. ``repr`` and ``str`` list
    option keys only so secret option values are never leaked in logs or errors.
    """

    provider_id: str | None
    factory_path: str
    options: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}), repr=False, compare=False)
    config_fingerprint: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.options, Mapping):
            raise TypeError("SandboxProviderConfigView.options must be a mapping.")
        object.__setattr__(self, "options", _freeze_value(self.options))

    def __repr__(self) -> str:
        keys = tuple(sorted(self.options))
        return f"SandboxProviderConfigView(provider_id={self.provider_id!r}, factory_path={self.factory_path!r}, option_keys={keys!r}, config_fingerprint={self.config_fingerprint!r})"


ProviderConfigViewResolver = Callable[[], SandboxProviderConfigView | None]
_provider_config_view_resolver: ProviderConfigViewResolver | None = None
_UNSET: Any = object()
_provider_config_view_override: ContextVar[Any] = ContextVar("_provider_config_view_override", default=_UNSET)


def register_provider_config_view_resolver(resolver: ProviderConfigViewResolver | None) -> None:
    """Register host binding resolver; pass None to unregister."""
    global _provider_config_view_resolver
    _provider_config_view_resolver = resolver


@contextmanager
def use_provider_config_view(view: SandboxProviderConfigView | None) -> Iterator[None]:
    """Context-local override for offline provider tests; pass None to explicitly suppress host view.

    Note that ``threading.Thread`` does not automatically inherit ``ContextVar``
    values; copy the context explicitly when spawning worker threads.
    """
    token = _provider_config_view_override.set(view)
    try:
        yield
    finally:
        _provider_config_view_override.reset(token)


def get_active_provider_config_view() -> SandboxProviderConfigView | None:
    """Return the active provider configuration view, or ``None`` if unbound."""
    override = _provider_config_view_override.get()
    if override is not _UNSET:
        return override
    resolver = _provider_config_view_resolver
    return resolver() if resolver is not None else None
