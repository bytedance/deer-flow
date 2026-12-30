"""Read-only, deeply frozen, zero-I/O provider configuration view."""

from __future__ import annotations

import collections as _collections
import datetime as _dt
import decimal as _decimal
import enum as _enum
import pathlib as _pathlib
import re as _re
import uuid as _uuid
import zoneinfo as _zoneinfo
from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

_MAX_FREEZE_DEPTH = 64

_EXACT_IMMUTABLE_SCALARS: frozenset[type[Any]] = frozenset(
    {
        type(None),
        bool,
        int,
        float,
        complex,
        str,
        bytes,
        range,
        _decimal.Decimal,
        _uuid.UUID,
        _dt.date,
        _dt.time,
        _dt.datetime,
        _dt.timedelta,
        _dt.timezone,
        _zoneinfo.ZoneInfo,
        _pathlib.PurePath,
        _pathlib.PurePosixPath,
        _pathlib.PureWindowsPath,
        _pathlib.Path,
        _pathlib.PosixPath,
        _pathlib.WindowsPath,
        _re.Pattern,
    }
)

_EXACT_IMMUTABLE_TZINFOS: frozenset[type[Any]] = frozenset({_dt.timezone, _zoneinfo.ZoneInfo})


def _is_exact_immutable_scalar(value: Any) -> bool:
    if type(value) not in _EXACT_IMMUTABLE_SCALARS:
        return False
    if isinstance(value, (_dt.datetime, _dt.time)):
        return value.tzinfo is None or type(value.tzinfo) in _EXACT_IMMUTABLE_TZINFOS
    return True


def _freeze_buffer_to_bytes(value: bytearray | memoryview) -> bytes:
    """Return an exact immutable ``bytes`` copy without invoking overridden ``__bytes__``."""
    if isinstance(value, memoryview):
        return value.tobytes()
    with memoryview(value) as mv:
        return mv.tobytes()


def _freeze_pydantic_secret(value: Any, *, _path: str) -> Any | None:
    """Return an isolated copy of exact ``pydantic.types.SecretStr``/``SecretBytes``, or ``None``."""
    cls = type(value)
    if cls.__module__ != "pydantic.types" or cls.__name__ not in {"SecretStr", "SecretBytes"}:
        return None
    getter = getattr(value, "get_secret_value", None)
    if not callable(getter):
        return None
    raw = getter()
    if cls.__name__ == "SecretStr":
        if type(raw) is not str:
            raise TypeError(f"SandboxProviderConfigView SecretStr value at {_path!r} must wrap a str.")
        return cls(raw)
    if isinstance(raw, (bytearray, memoryview)):
        raw = _freeze_buffer_to_bytes(raw)
    if type(raw) is not bytes:
        raise TypeError(f"SandboxProviderConfigView SecretBytes value at {_path!r} must wrap bytes.")
    return cls(raw)


def _freeze_value(value: Any, *, _seen: set[int] | None = None, _depth: int = 0, _path: str = "options") -> Any:
    if _is_exact_immutable_scalar(value):
        return value
    if isinstance(value, (bytearray, memoryview)):
        return _freeze_buffer_to_bytes(value)
    secret_copy = _freeze_pydantic_secret(value, _path=_path)
    if secret_copy is not None:
        return secret_copy
    if isinstance(value, _enum.Enum):
        if _is_exact_immutable_scalar(value.value):
            return value
        raise TypeError(f"SandboxProviderConfigView options at {_path!r} do not support Enum member with unsupported value type {type(value.value).__qualname__!r}.")
    if isinstance(value, (str, bytes, _collections.UserString)):
        raise TypeError(f"SandboxProviderConfigView options at {_path!r} do not support value of type {type(value).__qualname__!r}.")
    if isinstance(value, Mapping):
        if _depth > _MAX_FREEZE_DEPTH:
            raise ValueError(f"SandboxProviderConfigView option nesting at {_path!r} exceeds maximum depth ({_MAX_FREEZE_DEPTH}).")
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            raise ValueError(f"SandboxProviderConfigView options at {_path!r} must not contain circular references.")
        seen.add(obj_id)
        try:
            frozen_items: dict[str, Any] = {}
            for key, item in value.items():
                if type(key) is str:
                    normalized_key = key
                elif isinstance(key, _enum.Enum) and isinstance(key, str) and type(key.value) is str:
                    normalized_key = key.value
                else:
                    raise TypeError(f"SandboxProviderConfigView option mapping keys must be strings (at {_path!r}).")
                frozen_items[normalized_key] = _freeze_value(item, _seen=seen, _depth=_depth + 1, _path=f"{_path}.{normalized_key}")
            return MappingProxyType(frozen_items)
        finally:
            seen.discard(obj_id)
    if isinstance(value, Sequence):
        if _depth > _MAX_FREEZE_DEPTH:
            raise ValueError(f"SandboxProviderConfigView option nesting at {_path!r} exceeds maximum depth ({_MAX_FREEZE_DEPTH}).")
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            raise ValueError(f"SandboxProviderConfigView options at {_path!r} must not contain circular references.")
        seen.add(obj_id)
        try:
            return tuple(_freeze_value(item, _seen=seen, _depth=_depth + 1, _path=f"{_path}[{idx}]") for idx, item in enumerate(value))
        finally:
            seen.discard(obj_id)
    if isinstance(value, AbstractSet):
        if _depth > _MAX_FREEZE_DEPTH:
            raise ValueError(f"SandboxProviderConfigView option nesting at {_path!r} exceeds maximum depth ({_MAX_FREEZE_DEPTH}).")
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            raise ValueError(f"SandboxProviderConfigView options at {_path!r} must not contain circular references.")
        seen.add(obj_id)
        try:
            frozen_elements = [_freeze_value(item, _seen=seen, _depth=_depth + 1, _path=f"{_path}[]") for item in value]
            try:
                return frozenset(frozen_elements)
            except TypeError:
                raise TypeError(f"SandboxProviderConfigView options at {_path!r} contain an unhashable set element.") from None
        finally:
            seen.discard(obj_id)
    raise TypeError(f"SandboxProviderConfigView options at {_path!r} do not support value of type {type(value).__qualname__!r}.")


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
    """Context-local override for ``get_active_provider_config_view()``.

    Used both in offline provider tests (pass a synthetic view, or ``None`` to
    suppress an active host view) and by the host during cold-start provider
    construction so constructors see validated options before the process-wide
    binding is published. Because host construction scopes its validated view
    around ``cls(**kwargs)``, cold-start construction always sees the validated
    binding even if an outer caller suppressed the view with ``None``.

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
