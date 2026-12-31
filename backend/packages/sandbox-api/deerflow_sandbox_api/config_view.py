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
        try:
            hash(value)
        except TypeError:
            raise TypeError(f"SandboxProviderConfigView options at {_path!r} contain an unhashable value of type {type(value).__qualname__!r}.") from None
        return value
    if isinstance(value, (bytearray, memoryview)):
        return _freeze_buffer_to_bytes(value)
    secret_copy = _freeze_pydantic_secret(value, _path=_path)
    if secret_copy is not None:
        return secret_copy
    if isinstance(value, _enum.Enum):
        if _is_exact_immutable_scalar(value.value):
            try:
                hash(value)
                hash(value.value)
            except TypeError:
                raise TypeError(f"SandboxProviderConfigView options at {_path!r} contain an unhashable Enum member of type {type(value).__qualname__!r}.") from None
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


def _hashable_frozen_value(value: Any) -> Any:
    """Convert an already-frozen option value tree into a hashable key."""
    if isinstance(value, Mapping):
        return ("mapping", tuple((key, _hashable_frozen_value(value[key])) for key in sorted(value)))
    if isinstance(value, tuple):
        return ("tuple", tuple(_hashable_frozen_value(item) for item in value))
    if isinstance(value, frozenset):
        return ("frozenset", value)
    return value


@dataclass(frozen=True, slots=True, eq=False)
class SandboxProviderConfigView:
    """Narrow, deeply frozen, hashable view of the active sandbox provider binding.

    Exposes only provider-relevant fields (``provider_id``, ``factory_path``,
    deeply read-only ``options``, and ``config_fingerprint``) without
    host-control-plane ``capabilities`` or disk I/O. ``repr`` and ``str`` list
    option keys only so secret option values are never leaked in logs or errors.

    Equality and hashing:
    - When ``config_fingerprint`` is non-empty (e.g. host-bound views), equality
      and ``hash()`` operate in O(1) over ``(provider_id, factory_path,
      config_fingerprint)`` and intentionally ignore ``options`` (matching
      ``EffectiveSandboxBindingSpec``).
    - When ``config_fingerprint`` is empty (``""``, the default for lightweight
      standalone/test views), equality and ``hash()`` include the deeply frozen
      ``options`` so views with different options do not silently compare equal
      or collide as dict/set keys.
    """

    provider_id: str | None
    factory_path: str
    options: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}), repr=False)
    config_fingerprint: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.options, Mapping):
            raise TypeError("SandboxProviderConfigView.options must be a mapping.")
        object.__setattr__(self, "options", _freeze_value(self.options))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SandboxProviderConfigView):
            return NotImplemented
        if (self.provider_id, self.factory_path, self.config_fingerprint) != (
            other.provider_id,
            other.factory_path,
            other.config_fingerprint,
        ):
            return False
        if self.config_fingerprint:
            return True
        return self.options == other.options

    def __hash__(self) -> int:
        if self.config_fingerprint:
            return hash((self.provider_id, self.factory_path, self.config_fingerprint))
        return hash((self.provider_id, self.factory_path, self.config_fingerprint, _hashable_frozen_value(self.options)))

    def __repr__(self) -> str:
        keys = tuple(sorted(self.options))
        return f"SandboxProviderConfigView(provider_id={self.provider_id!r}, factory_path={self.factory_path!r}, option_keys={keys!r}, config_fingerprint={self.config_fingerprint!r})"


_REVOKED: Any = object()


class _OverrideFrame:
    """Linked override frame revoked on exit so inherited async contexts fall through."""

    __slots__ = ("view", "parent")

    def __init__(self, view: SandboxProviderConfigView | None, parent: _OverrideFrame | None) -> None:
        self.view = view
        self.parent = parent


ProviderConfigViewResolver = Callable[[], SandboxProviderConfigView | None]
_provider_config_view_resolver: ProviderConfigViewResolver | None = None
_provider_config_view_override: ContextVar[_OverrideFrame | None] = ContextVar("_provider_config_view_override", default=None)


def register_provider_config_view_resolver(resolver: ProviderConfigViewResolver | None) -> None:
    """Register host binding resolver; pass None to unregister."""
    global _provider_config_view_resolver
    _provider_config_view_resolver = resolver


@contextmanager
def use_provider_config_view(view: SandboxProviderConfigView | None) -> Iterator[None]:
    """Context-local, exit-revocable override for ``get_active_provider_config_view()``.

    Used both in offline provider tests (pass a synthetic view, or ``None`` to
    suppress an active host view) and by the host during cold-start provider
    construction so constructors see validated options before the process-wide
    binding is published. Because host construction scopes its validated view
    around ``cls(**kwargs)``, cold-start construction always sees the validated
    binding even if an outer caller suppressed the view with ``None``.

    The override is atomically revoked and its view reference released in
    ``finally`` on exit, so callbacks or tasks that copied the context (e.g.
    via ``loop.call_soon()`` or ``asyncio.create_task()``) automatically fall
    through to any still-active outer override or the active host resolver
    without retaining stale views or secrets.

    Note that ``threading.Thread`` does not automatically inherit ``ContextVar``
    values; copy the context explicitly when spawning worker threads.
    """
    parent = _provider_config_view_override.get()
    while parent is not None and parent.view is _REVOKED:
        parent = parent.parent
    frame = _OverrideFrame(view, parent)
    token = _provider_config_view_override.set(frame)
    try:
        yield
    finally:
        frame.view = _REVOKED
        _provider_config_view_override.reset(token)


def get_active_provider_config_view() -> SandboxProviderConfigView | None:
    """Return the active provider configuration view, or ``None`` if unbound."""
    frame = _provider_config_view_override.get()
    while frame is not None:
        view = frame.view
        if view is not _REVOKED:
            return view
        frame = frame.parent
    resolver = _provider_config_view_resolver
    return resolver() if resolver is not None else None
