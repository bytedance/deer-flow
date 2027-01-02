"""Pure pre-construction sandbox configuration validation and normalization.

This module is strictly SDK-free at import time: it never imports any sandbox
provider module (``deerflow.community.*``, ``deerflow.sandbox.local.*``) or
third-party SDK. Descriptor ``validate_config`` hooks are resolved lazily only
when a descriptor declares one and ``resolve_and_validate_sandbox_config()`` is
invoked.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, get_args

from pydantic import BaseModel, RootModel, SecretBytes, SecretStr, ValidationError
from pydantic_core import PydanticSerializationError

from .catalog import (
    LarkCliRuntimeMode,
    SandboxCapabilities,
    SandboxProviderDescriptor,
    _split_valid_class_path,
    get_builtin_sandbox_descriptors,
    is_local_namespace_module,
    resolve_sandbox_capabilities,
    resolve_sandbox_descriptor,
    resolve_sandbox_factory_path,
)

if TYPE_CHECKING:
    from deerflow.config.sandbox_config import SandboxConfig

logger = logging.getLogger(__name__)

_MAX_NESTING_DEPTH = 64
_VALID_LARK_CLI_RUNTIME_MODES: frozenset[str] = frozenset(get_args(LarkCliRuntimeMode))


def _validate_capabilities(capabilities: Any) -> SandboxCapabilities:
    """Validate that a capability resolver returned a well-typed ``SandboxCapabilities``."""
    if type(capabilities) is not SandboxCapabilities:
        raise SandboxConfigValidationError("Sandbox provider capability resolver returned an invalid capabilities object.")
    if type(capabilities.supports_isolated_bash) is not bool or type(capabilities.supports_prewarm) is not bool:
        raise SandboxConfigValidationError("Sandbox provider capability resolver returned non-boolean capability flags.")
    if type(capabilities.lark_cli_runtime_mode) is not str or capabilities.lark_cli_runtime_mode not in _VALID_LARK_CLI_RUNTIME_MODES:
        raise SandboxConfigValidationError("Sandbox provider capability resolver returned an invalid lark_cli_runtime_mode.")
    return capabilities


class SandboxConfigValidationError(ValueError):
    """Raised when startup sandbox configuration is invalid or conflicting.

    Error messages name only configuration paths and structural reasons — never
    raw configuration values or secrets.
    """


def _is_mock_object(obj: Any) -> bool:
    """Return True if *obj* is a ``unittest.mock`` double without importing ``unittest.mock``."""
    return any(isinstance(cls.__module__, str) and (cls.__module__ == "unittest.mock" or cls.__module__.startswith("unittest.mock.")) for cls in type(obj).__mro__)


def _extract_object_attrs(obj: Any, *, declared_fields: set[str]) -> dict[str, Any]:
    """Collect declared ``SandboxConfig`` class attributes overlaid with instance ``__dict__``.

    Scoping class-attribute fallback to *declared_fields* preserves compatibility
    with class-attribute test doubles (``class _Sb: use = ...`` and
    ``_ClassOnlyDouble``) without pulling unrelated class constants such as
    ``logger`` into ``raw_extras`` or the config fingerprint.
    """
    attrs: dict[str, Any] = {}
    for cls in reversed(type(obj).__mro__):
        if cls is object:
            continue
        for key, val in cls.__dict__.items():
            if key not in declared_fields:
                continue
            if callable(val) or isinstance(val, (classmethod, staticmethod, property)) or hasattr(val, "__get__"):
                continue
            attrs[key] = val
    attrs.update(vars(obj))
    return attrs


def _is_valid_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_valid_int_str(value: int) -> bool:
    try:
        str(value)
    except ValueError:
        return False
    return True


def _is_valid_config_key(key: object) -> bool:
    return isinstance(key, str) and bool(key) and key == key.strip() and _is_valid_utf8(key)


def _require_valid_top_level_keys(keys: Any) -> None:
    for key in keys:
        if not _is_valid_config_key(key):
            raise SandboxConfigValidationError("Invalid sandbox configuration: top-level keys must be non-empty UTF-8 strings without surrounding whitespace.")


def _values_equal_strict(left: Any, right: Any) -> bool:
    """Compare standard config values while keeping ``bool`` and ``int`` distinct.

    Exotic objects whose ``__eq__`` raises or returns non-boolean values are
    outside the config-model contract and fall back to inequality.
    """
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    try:
        return bool(left == right)
    except Exception:
        return False


@contextmanager
def _track_cycle(value: Any, *, field_path: str, seen: set[int], depth: int) -> Iterator[set[int]]:
    if depth > _MAX_NESTING_DEPTH:
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' exceeds maximum nesting depth ({_MAX_NESTING_DEPTH}).")
    obj_id = id(value)
    if obj_id in seen:
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' contains a circular reference.")
    seen.add(obj_id)
    try:
        yield seen
    finally:
        seen.discard(obj_id)


def _contains_secret_wrapper(value: Any, *, field_path: str, _seen: set[int] | None = None, _depth: int = 0) -> bool:
    if _depth > _MAX_NESTING_DEPTH:
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' exceeds maximum nesting depth ({_MAX_NESTING_DEPTH}).")
    if isinstance(value, (SecretStr, SecretBytes)):
        return True
    if isinstance(value, BaseModel):
        dumped: Any = None
        ok = False
        try:
            dumped = value.model_dump(mode="python", serialize_as_any=True)
            ok = True
        except Exception:
            ok = False
        if not ok:
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not JSON-serializable.")
        return _contains_secret_wrapper(dumped, field_path=field_path, _seen=_seen, _depth=_depth + 1)
    if not isinstance(value, (Mapping, list, tuple, set, frozenset)):
        return False
    seen = set() if _seen is None else _seen
    obj_id = id(value)
    if obj_id in seen:
        return False
    seen.add(obj_id)
    try:
        if isinstance(value, Mapping):
            return any(_contains_secret_wrapper(k, field_path=field_path, _seen=seen, _depth=_depth + 1) or _contains_secret_wrapper(v, field_path=field_path, _seen=seen, _depth=_depth + 1) for k, v in value.items())
        return any(_contains_secret_wrapper(item, field_path=field_path, _seen=seen, _depth=_depth + 1) for item in value)
    finally:
        seen.discard(obj_id)


def _merge_secrets_into_json_dump(py_val: Any, json_val: Any, *, field_path: str, depth: int = 0) -> Any:
    """Preserve unmasked ``SecretStr`` values, canonicalize sets, and fail closed on shape divergence."""
    if depth > _MAX_NESTING_DEPTH:
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' exceeds maximum nesting depth ({_MAX_NESTING_DEPTH}).")
    if isinstance(py_val, (SecretStr, SecretBytes)):
        return py_val
    if isinstance(py_val, BaseModel):
        return _dump_basemodel_preserving_secrets(py_val, field_path=field_path, depth=depth + 1)
    if isinstance(py_val, (set, frozenset)):
        if any(_contains_secret_wrapper(item, field_path=f"{field_path}[]", _depth=depth + 1) for item in py_val):
            raise SandboxConfigValidationError(f"Sandbox configuration set at '{field_path}' must not contain secret values.")
        if not isinstance(json_val, (list, tuple)) or len(json_val) != len(py_val):
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' has incompatible JSON serialization shape.")
        # Recursively merge elements (handling nested frozensets) and sort by
        # canonical JSON so BaseModel ``set`` fields produce identical
        # fingerprints regardless of PYTHONHASHSEED iteration order.
        merged_entries = [_merge_secrets_into_json_dump(p, j, field_path=f"{field_path}[]", depth=depth + 1) for p, j in zip(py_val, json_val, strict=True)]
        keyed_entries = [(_canonical_json(entry, field_path=f"{field_path}[]"), entry) for entry in merged_entries]
        return [entry for _, entry in sorted(keyed_entries, key=lambda pair: pair[0])]
    if isinstance(py_val, Mapping):
        if not isinstance(json_val, Mapping):
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' has incompatible JSON serialization shape.")
        for key in py_val:
            if isinstance(key, (SecretStr, SecretBytes)):
                raise SandboxConfigValidationError(f"Sandbox configuration mapping at '{field_path}' must not use secret keys.")
            if not isinstance(key, str):
                raise SandboxConfigValidationError(f"Sandbox configuration mapping at '{field_path}' must use string keys.")
            if not _is_valid_utf8(key):
                raise SandboxConfigValidationError(f"Sandbox configuration mapping at '{field_path}' contains a non-UTF-8 key.")
        if set(py_val.keys()) != set(json_val.keys()):
            raise SandboxConfigValidationError(f"Sandbox configuration mapping at '{field_path}' has incompatible JSON serialization shape.")
        return {key: _merge_secrets_into_json_dump(item, json_val[key], field_path=f"{field_path}.{key}", depth=depth + 1) for key, item in py_val.items()}
    if isinstance(py_val, (list, tuple)):
        if not isinstance(json_val, (list, tuple)) or len(py_val) != len(json_val):
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' has incompatible JSON serialization shape.")
        return [_merge_secrets_into_json_dump(p, j, field_path=f"{field_path}[{idx}]", depth=depth + 1) for idx, (p, j) in enumerate(zip(py_val, json_val, strict=True))]
    if isinstance(py_val, (type(None), bool, int, float, str)) and isinstance(json_val, (Mapping, list, tuple)):
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' has incompatible JSON serialization shape.")
    return json_val


def _audit_basemodel_tree(value: Any, *, field_path: str, _seen: set[int] | None = None, _depth: int = 0) -> None:
    """Reject ``Field(exclude=True)`` on a model or any nested model before dumping."""
    if _depth > _MAX_NESTING_DEPTH:
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' exceeds maximum nesting depth ({_MAX_NESTING_DEPTH}).")
    seen = set() if _seen is None else _seen
    if isinstance(value, RootModel):
        with _track_cycle(value, field_path=field_path, seen=seen, depth=_depth):
            _audit_basemodel_tree(value.root, field_path=field_path, _seen=seen, _depth=_depth + 1)
        return
    if isinstance(value, BaseModel):
        with _track_cycle(value, field_path=field_path, seen=seen, depth=_depth):
            for name, field_info in type(value).model_fields.items():
                if field_info.exclude is True or getattr(field_info, "exclude_if", None) is not None:
                    raise SandboxConfigValidationError(f"Sandbox configuration model at '{field_path}' omits declared fields from serialization.")
                _audit_basemodel_tree(getattr(value, name), field_path=f"{field_path}.{name}", _seen=seen, _depth=_depth + 1)
            for key, extra_val in (value.model_extra or {}).items():
                extra_path = f"{field_path}.{key}" if isinstance(key, str) and _is_valid_utf8(key) else field_path
                _audit_basemodel_tree(extra_val, field_path=extra_path, _seen=seen, _depth=_depth + 1)
        return
    if isinstance(value, Mapping):
        with _track_cycle(value, field_path=field_path, seen=seen, depth=_depth):
            for key, item in value.items():
                item_path = f"{field_path}.{key}" if isinstance(key, str) and _is_valid_utf8(key) else field_path
                _audit_basemodel_tree(item, field_path=item_path, _seen=seen, _depth=_depth + 1)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        with _track_cycle(value, field_path=field_path, seen=seen, depth=_depth):
            for idx, item in enumerate(value):
                _audit_basemodel_tree(item, field_path=f"{field_path}[{idx}]", _seen=seen, _depth=_depth + 1)


def _verify_model_fields_preserved(
    orig: Any,
    dumped: Any,
    *,
    field_path: str,
    _seen: set[int] | None = None,
    _depth: int = 0,
) -> None:
    """Reject any root or nested BaseModel whose dump silently omits runtime fields."""
    if _depth > _MAX_NESTING_DEPTH:
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' exceeds maximum nesting depth ({_MAX_NESTING_DEPTH}).")
    seen = set() if _seen is None else _seen
    if isinstance(orig, RootModel):
        with _track_cycle(orig, field_path=field_path, seen=seen, depth=_depth):
            _verify_model_fields_preserved(orig.root, dumped, field_path=field_path, _seen=seen, _depth=_depth + 1)
        return
    if isinstance(orig, BaseModel):
        with _track_cycle(orig, field_path=field_path, seen=seen, depth=_depth):
            if not isinstance(dumped, Mapping):
                raise SandboxConfigValidationError(f"Sandbox configuration model at '{field_path}' omits declared fields from serialization.")
            expected_fields = set(type(orig).model_fields) | set((orig.model_extra or {}).keys())
            if not expected_fields.issubset(dumped.keys()):
                raise SandboxConfigValidationError(f"Sandbox configuration model at '{field_path}' omits declared fields from serialization.")
            for name in type(orig).model_fields:
                _verify_model_fields_preserved(getattr(orig, name), dumped[name], field_path=f"{field_path}.{name}", _seen=seen, _depth=_depth + 1)
            for key, extra_val in (orig.model_extra or {}).items():
                extra_path = f"{field_path}.{key}" if isinstance(key, str) and _is_valid_utf8(key) else field_path
                _verify_model_fields_preserved(extra_val, dumped[key], field_path=extra_path, _seen=seen, _depth=_depth + 1)
        return
    if isinstance(orig, Mapping):
        if not isinstance(dumped, Mapping) or not set(orig.keys()).issubset(dumped.keys()):
            raise SandboxConfigValidationError(f"Sandbox configuration mapping at '{field_path}' omits entries from serialization.")
        with _track_cycle(orig, field_path=field_path, seen=seen, depth=_depth):
            for key, item in orig.items():
                item_path = f"{field_path}.{key}" if isinstance(key, str) and _is_valid_utf8(key) else field_path
                _verify_model_fields_preserved(item, dumped[key], field_path=item_path, _seen=seen, _depth=_depth + 1)
        return
    if isinstance(orig, (list, tuple)):
        if not isinstance(dumped, (list, tuple)) or len(orig) != len(dumped):
            raise SandboxConfigValidationError(f"Sandbox configuration sequence at '{field_path}' omits entries from serialization.")
        with _track_cycle(orig, field_path=field_path, seen=seen, depth=_depth):
            for idx, (orig_item, dumped_item) in enumerate(zip(orig, dumped, strict=True)):
                _verify_model_fields_preserved(orig_item, dumped_item, field_path=f"{field_path}[{idx}]", _seen=seen, _depth=_depth + 1)
        return
    if isinstance(orig, (set, frozenset)):
        if not isinstance(dumped, (set, frozenset, list, tuple)) or len(orig) != len(dumped):
            raise SandboxConfigValidationError(f"Sandbox configuration set at '{field_path}' omits entries from serialization.")


def _dump_basemodel_preserving_secrets(model: BaseModel, *, field_path: str, depth: int = 0) -> Any:
    """Dump *model* to JSON-safe primitives while preserving unmasked ``SecretStr`` and deterministic sets.

    Uses ``serialize_as_any=True`` so polymorphic nested model subclasses retain
    their runtime fields, and fails closed when any declared or extra runtime
    field is omitted from serialization (for example ``Field(exclude=True)`` or
    a lossy serializer on *model* or any nested model), preventing hidden fields
    from silently colliding on ``config_fingerprint``. ``RootModel`` dumps
    directly to its root value and audits nested models recursively.
    Custom constant-output serializers are outside the config-model contract.
    """
    _audit_basemodel_tree(model, field_path=field_path, _depth=depth)
    py_dumped: Any = None
    json_dumped: Any = None
    ok = False
    try:
        py_dumped = model.model_dump(mode="python", serialize_as_any=True)
        json_dumped = model.model_dump(mode="json", serialize_as_any=True)
        ok = True
    except (PydanticSerializationError, TypeError, ValueError, RecursionError):
        ok = False
    if not ok:
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not JSON-serializable.")
    _verify_model_fields_preserved(model, py_dumped, field_path=field_path, _depth=depth)
    return _merge_secrets_into_json_dump(py_dumped, json_dumped, field_path=field_path, depth=depth)


def _freeze_option_value(value: Any, *, field_path: str, _seen: set[int] | None = None, _depth: int = 0) -> Any:
    """Recursively freeze option containers so neither callers nor hooks can mutate them.

    Set policy: ``resolve_and_validate_sandbox_config`` rejects raw ``set`` values
    (not JSON-serializable) and canonicalizes secret-free ``BaseModel`` set fields
    into sorted tuples; direct ``EffectiveSandboxBindingSpec`` construction freezes
    ``set`` values into ``frozenset`` (failing cleanly if elements become unhashable).
    """
    if isinstance(value, SecretStr):
        return value
    seen = set() if _seen is None else _seen
    if isinstance(value, Mapping):
        with _track_cycle(value, field_path=field_path, seen=seen, depth=_depth):
            frozen: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise SandboxConfigValidationError(f"Sandbox configuration mapping at '{field_path}' must use string keys.")
                if not _is_valid_utf8(key):
                    raise SandboxConfigValidationError(f"Sandbox configuration mapping at '{field_path}' contains a non-UTF-8 key.")
                frozen[key] = _freeze_option_value(item, field_path=f"{field_path}.{key}", _seen=seen, _depth=_depth + 1)
            return MappingProxyType(frozen)
    if isinstance(value, (list, tuple, set, frozenset)):
        with _track_cycle(value, field_path=field_path, seen=seen, depth=_depth):
            items = [_freeze_option_value(item, field_path=f"{field_path}[{idx}]", _seen=seen, _depth=_depth + 1) for idx, item in enumerate(value)]
            if isinstance(value, (set, frozenset)):
                frozen_set: frozenset[Any] | None = None
                try:
                    frozen_set = frozenset(items)
                except TypeError:
                    frozen_set = None
                if frozen_set is None:
                    raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not hashable after freezing.")
                return frozen_set
            return tuple(items)
    if isinstance(value, BaseModel):
        if _depth > _MAX_NESTING_DEPTH:
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' exceeds maximum nesting depth ({_MAX_NESTING_DEPTH}).")
        return _freeze_option_value(_dump_basemodel_preserving_secrets(value, field_path=field_path, depth=_depth + 1), field_path=field_path, _seen=seen, _depth=_depth + 1)
    return value


@dataclass(frozen=True, slots=True)
class EffectiveSandboxBindingSpec:
    """Immutable, secret-safe validated sandbox startup binding specification.

    Equality and hashing are defined over ``(provider_id, factory_path,
    capabilities, config_fingerprint)``. Excluding ``effective_options`` from
    comparison ensures that specs for the same descriptor differing only in
    legacy-vs-``sandbox.options`` spelling (or schema-coerced values such as
    ``120`` vs ``120.0`` on a declared float field) compare equal. Because
    ``provider_id`` and ``capabilities`` sit outside the fingerprint payload,
    ``config_fingerprint`` alone is only a sufficient cache key per descriptor;
    callers caching across descriptors should key on the spec itself.
    """

    provider_id: str | None
    factory_path: str
    capabilities: SandboxCapabilities
    effective_options: Mapping[str, Any] = field(repr=False, compare=False)
    config_fingerprint: str

    def __post_init__(self) -> None:
        _validate_capabilities(self.capabilities)
        if not isinstance(self.effective_options, Mapping):
            raise TypeError("effective_options must be a mapping")
        object.__setattr__(
            self,
            "effective_options",
            _freeze_option_value(self.effective_options, field_path="sandbox.options"),
        )

    def __hash__(self) -> int:
        return hash((self.provider_id, self.factory_path, self.capabilities, self.config_fingerprint))

    def __repr__(self) -> str:
        option_keys = tuple(sorted(self.effective_options))
        return f"{type(self).__name__}(provider_id={self.provider_id!r}, factory_path={self.factory_path!r}, capabilities={self.capabilities!r}, option_keys={option_keys!r}, config_fingerprint={self.config_fingerprint!r})"

    def __str__(self) -> str:
        return self.__repr__()


def _validate_raw_options(value: Any) -> dict[str, Any]:
    # Keep key rules in sync with ``SandboxConfig._validate_options`` in ``sandbox_config.py``.
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise SandboxConfigValidationError("Invalid sandbox configuration: 'sandbox.options' must be a mapping.")
    validated: dict[str, Any] = {}
    for key, item in value.items():
        if not _is_valid_config_key(key):
            raise SandboxConfigValidationError("Invalid sandbox configuration: 'sandbox.options' keys must be non-empty UTF-8 strings without surrounding whitespace.")
        validated[key] = item
    return validated


def _normalize_for_canonical_json(value: Any, *, field_path: str, _seen: set[int] | None = None, _depth: int = 0) -> Any:
    if value is None or isinstance(value, bool):
        return value

    if isinstance(value, SecretStr):
        secret_text = value.get_secret_value()
        if not _is_valid_utf8(secret_text):
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not valid UTF-8.")
        return secret_text

    if isinstance(value, SecretBytes):
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not JSON-serializable.")

    if isinstance(value, str):
        if not _is_valid_utf8(value):
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not valid UTF-8.")
        return value

    if isinstance(value, int):
        if not _is_valid_int_str(value):
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not JSON-serializable.")
        return value

    if isinstance(value, float):
        if not math.isfinite(value):
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not JSON-serializable.")
        # Preserve int vs float distinction for untyped extras/options (some
        # providers treat 2 vs 2.0 differently); only collapse IEEE-754 -0.0
        # into 0.0. Declared float fields (e.g. bash_command_timeout) coerce
        # int -> float uniformly through SandboxConfig's schema.
        return 0.0 if value == 0.0 else value

    if isinstance(value, BaseModel):
        if _depth > _MAX_NESTING_DEPTH:
            raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' exceeds maximum nesting depth ({_MAX_NESTING_DEPTH}).")
        dumped = _dump_basemodel_preserving_secrets(value, field_path=field_path, depth=_depth + 1)
        return _normalize_for_canonical_json(dumped, field_path=field_path, _seen=_seen, _depth=_depth + 1)

    seen = set() if _seen is None else _seen
    if isinstance(value, Mapping):
        with _track_cycle(value, field_path=field_path, seen=seen, depth=_depth):
            normalized: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise SandboxConfigValidationError(f"Sandbox configuration mapping at '{field_path}' must use string keys.")
                if not _is_valid_utf8(key):
                    raise SandboxConfigValidationError(f"Sandbox configuration mapping at '{field_path}' contains a non-UTF-8 key.")
                normalized[key] = _normalize_for_canonical_json(item, field_path=f"{field_path}.{key}", _seen=seen, _depth=_depth + 1)
            return normalized

    if isinstance(value, (list, tuple)):
        with _track_cycle(value, field_path=field_path, seen=seen, depth=_depth):
            return [_normalize_for_canonical_json(item, field_path=f"{field_path}[{idx}]", _seen=seen, _depth=_depth + 1) for idx, item in enumerate(value)]

    raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not JSON-serializable.")


def _canonical_json(value: Any, *, field_path: str) -> str:
    """Serialize *value* into deterministic JSON without echoing raw values on error."""
    normalized = _normalize_for_canonical_json(value, field_path=field_path)
    serialized: str | None = None
    try:
        serialized = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (PydanticSerializationError, TypeError, ValueError, RecursionError):
        serialized = None
    if serialized is None:
        raise SandboxConfigValidationError(f"Sandbox configuration value at '{field_path}' is not JSON-serializable.")
    return serialized


def _resolve_descriptor_and_factory(
    normalized_use: str,
    descriptor: SandboxProviderDescriptor | None,
) -> tuple[SandboxProviderDescriptor | None, str]:
    """Resolve and validate ``(descriptor, factory_path)`` without leaking ``sandbox.use``."""
    if descriptor is None:
        factory_path: str | None = None
        try:
            factory_path = resolve_sandbox_factory_path(normalized_use)
        except ValueError:
            factory_path = None
        if factory_path is None:
            if ":" in normalized_use:
                raise SandboxConfigValidationError("Invalid sandbox provider class path at 'sandbox.use'. Expected 'module.path:ClassName' or a registered provider ID.")
            raise SandboxConfigValidationError("Unknown sandbox provider at 'sandbox.use'. Expected a registered provider ID or a 'module.path:ClassName' class path.")
        return resolve_sandbox_descriptor(normalized_use), factory_path

    if not isinstance(descriptor, SandboxProviderDescriptor):
        raise SandboxConfigValidationError("Invalid sandbox provider descriptor.")
    if not isinstance(descriptor.factory, str) or descriptor.factory != descriptor.factory.strip() or _split_valid_class_path(descriptor.factory) is None:
        raise SandboxConfigValidationError(f"Sandbox provider descriptor '{descriptor.id}' has an invalid factory path.")

    canonical_descriptor_factory: str | None = None
    try:
        canonical_descriptor_factory = resolve_sandbox_factory_path(descriptor.factory)
    except ValueError:
        canonical_descriptor_factory = None
    if canonical_descriptor_factory != descriptor.factory:
        raise SandboxConfigValidationError(f"Sandbox provider descriptor '{descriptor.id}' must declare a canonical factory path.")

    for candidate in (normalized_use, descriptor.id, descriptor.factory):
        builtin_match = resolve_sandbox_descriptor(candidate)
        # Identity check (``is not``) is intentional: ``==`` can be spoofed by a
        # lying subclass or a cloned descriptor with weakened validation hooks.
        if builtin_match is not None and descriptor is not builtin_match:
            raise SandboxConfigValidationError(f"Sandbox configuration 'sandbox.use' does not match built-in descriptor '{builtin_match.id}'.")

    if resolve_sandbox_descriptor(normalized_use) is not None:
        return descriptor, descriptor.factory

    if normalized_use not in (descriptor.id, descriptor.factory, *descriptor.class_path_aliases):
        resolved_factory: str | None = None
        try:
            resolved_factory = resolve_sandbox_factory_path(normalized_use)
        except ValueError:
            resolved_factory = None
        if resolved_factory != descriptor.factory:
            raise SandboxConfigValidationError(f"Sandbox configuration 'sandbox.use' does not match descriptor '{descriptor.id}'.")
    return descriptor, descriptor.factory


def _extract_config_inputs(
    sandbox_config: Any,
    *,
    sandbox_config_cls: type[SandboxConfig],
    normalized_use: str,
    all_declared_fields: set[str],
    comparable_declared_fields: set[str],
) -> tuple[set[str], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Extract explicit declared fields, effective declared fields, extras, and options."""
    if type(sandbox_config) is sandbox_config_cls:
        explicit_declared = set(sandbox_config.model_fields_set) & comparable_declared_fields
        explicit_declared_values = {name: getattr(sandbox_config, name) for name in explicit_declared}
        raw_extras = dict(sandbox_config.model_extra or {})
        _require_valid_top_level_keys(raw_extras)
        raw_options = _validate_raw_options(getattr(sandbox_config, "options", None))
        return explicit_declared, explicit_declared_values, explicit_declared_values, raw_extras, raw_options

    if isinstance(sandbox_config, BaseModel):
        baseline_defaults = sandbox_config_cls(use=normalized_use)
        model_fields = type(sandbox_config).model_fields
        fields_set = set(sandbox_config.model_fields_set)
        raw_options = _validate_raw_options(getattr(sandbox_config, "options", None))

        explicit_declared: set[str] = set()
        explicit_declared_values: dict[str, Any] = {}
        effective_declared_values: dict[str, Any] = {}
        for name in comparable_declared_fields:
            if name not in model_fields:
                continue
            val = getattr(sandbox_config, name)
            if name in fields_set or not _values_equal_strict(val, getattr(baseline_defaults, name)):
                explicit_declared.add(name)
                explicit_declared_values[name] = val
                effective_declared_values[name] = val

        raw_extras: dict[str, Any] = {}
        for name in model_fields:
            if name in all_declared_fields:
                continue
            val = getattr(sandbox_config, name)
            if name in fields_set or val is not None:
                raw_extras[name] = val

        for key, val in (sandbox_config.model_extra or {}).items():
            if not _is_valid_config_key(key):
                raise SandboxConfigValidationError("Invalid sandbox configuration: top-level keys must be non-empty UTF-8 strings without surrounding whitespace.")
            if key in {"use", "options"}:
                continue
            if key in comparable_declared_fields:
                explicit_declared.add(key)
                explicit_declared_values[key] = val
                effective_declared_values[key] = val
            else:
                raw_extras[key] = val

        _require_valid_top_level_keys(raw_extras)
        return explicit_declared, explicit_declared_values, effective_declared_values, raw_extras, raw_options

    is_mapping = isinstance(sandbox_config, Mapping)
    raw_data = dict(sandbox_config) if is_mapping else _extract_object_attrs(sandbox_config, declared_fields=all_declared_fields)
    _require_valid_top_level_keys(raw_data)
    raw_options = _validate_raw_options(raw_data.get("options"))
    explicit_declared = set(raw_data.keys()) & comparable_declared_fields
    explicit_declared_values = {name: raw_data[name] for name in explicit_declared}
    raw_extras = {k: v for k, v in raw_data.items() if k not in all_declared_fields}
    return explicit_declared, explicit_declared_values, explicit_declared_values, raw_extras, raw_options


def _normalize_declared_field_value(
    sandbox_config_cls: type[SandboxConfig],
    normalized_use: str,
    field_name: str,
    value: Any,
) -> Any:
    """Normalize *value* through ``SandboxConfig.<field_name>`` when it validates cleanly.

    Notes for future built-in field migrations (PR 1.x):
    - Validation failures fall back to raw *value* to preserve permissive
      test-double semantics; providers migrating a declared field into
      ``sandbox.options`` should enforce strict option-side validation in their
      ``validate_config`` hook.
    - ``model_dump(mode="json")`` assumes declared ``SandboxConfig`` fields do
      not use ``SecretStr``/``SecretBytes`` (which would mask values to
      ``"**********"``).
    - Re-running ``model_validate`` assumes declared field validators are pure
      and side-effect-free; declared fields whose validators emit side-effect
      warnings (such as deprecated ``allow_host_bash``) must not be added to
      ``legacy_option_mappings``.
    """
    normalized: Any = None
    ok = False
    try:
        model = sandbox_config_cls.model_validate({"use": normalized_use, field_name: value})
        normalized = model.model_dump(mode="json", include={field_name})[field_name]
        ok = True
    except (ValidationError, PydanticSerializationError, TypeError, ValueError, RecursionError):
        ok = False
    return normalized if ok else value


def _format_common_validation_paths(exc: ValidationError, common_fields: set[str]) -> str:
    """Format secret-safe field paths from a ``SandboxConfig`` ``ValidationError``."""
    paths: set[str] = set()
    for err in exc.errors(include_input=False, include_url=False):
        loc = err.get("loc", ())
        if not loc:
            paths.add("sandbox")
            continue
        head = str(loc[0])
        if head == "environment":
            # Never echo arbitrary user-supplied mapping keys under environment.
            paths.add("sandbox.environment")
        elif head in common_fields:
            parts = [str(part) for part in loc if isinstance(part, (str, int))]
            paths.add("sandbox." + ".".join(parts))
        else:
            paths.add("sandbox")
    return ", ".join(sorted(paths)) if paths else "sandbox"


def _dump_common_fields(
    sandbox_config: Any,
    *,
    sandbox_config_cls: type[SandboxConfig],
    normalized_use: str,
    common_fields: set[str],
    effective_declared_values: Mapping[str, Any],
) -> dict[str, Any]:
    if type(sandbox_config) is sandbox_config_cls:
        # On Pydantic v2 ``extra="allow"`` models, ``model_dump(exclude=...)``
        # still includes ``model_extra`` keys; always use an explicit
        # ``include=common_fields`` whitelist and filter defensively.
        batch_dumped: dict[str, Any] | None = None
        try:
            dumped = sandbox_config.model_dump(mode="json", include=common_fields)
            batch_dumped = {k: v for k, v in dumped.items() if k in common_fields}
        except (PydanticSerializationError, TypeError, ValueError, RecursionError):
            batch_dumped = None
        if batch_dumped is not None:
            return batch_dumped
        return {key: _normalize_for_canonical_json(getattr(sandbox_config, key, None), field_path=f"sandbox.{key}") for key in sorted(common_fields)}

    effective_common = {k: effective_declared_values[k] for k in effective_declared_values if k in common_fields}
    batch_dumped = None
    validation_error_msg: str | None = None
    try:
        normalized_model = sandbox_config_cls.model_validate({"use": normalized_use, **effective_common})
        dumped = normalized_model.model_dump(mode="json", include=common_fields)
        batch_dumped = {k: v for k, v in dumped.items() if k in common_fields}
    except ValidationError as exc:
        paths = _format_common_validation_paths(exc, common_fields)
        validation_error_msg = f"Invalid sandbox configuration at: {paths}."
    except (PydanticSerializationError, TypeError, ValueError, RecursionError):
        validation_error_msg = "Invalid sandbox configuration: declared common fields could not be validated."
    if validation_error_msg is not None:
        raise SandboxConfigValidationError(validation_error_msg)
    assert batch_dumped is not None
    return batch_dumped


def _thaw_frozen_value(value: Any) -> Any:
    """Create a fresh independent mutable copy of a deep-frozen snapshot value."""
    if isinstance(value, Mapping):
        return {k: _thaw_frozen_value(v) for k, v in value.items()}
    if isinstance(value, (tuple, frozenset)):
        return [_thaw_frozen_value(item) for item in value]
    return value


def _make_callback_config_view(
    *,
    as_mapping: bool,
    factory_path: str,
    frozen_common: Mapping[str, Any],
    frozen_unconsumed_extras: Mapping[str, Any],
    frozen_effective_options: Mapping[str, Any],
) -> Any:
    """Derive an isolated mutable view of the normalized configuration for one callback."""
    data: dict[str, Any] = {
        "use": factory_path,
        **_thaw_frozen_value(frozen_common),
        **_thaw_frozen_value(frozen_unconsumed_extras),
        "options": _thaw_frozen_value(frozen_effective_options),
    }
    return data if as_mapping else SimpleNamespace(**data)


def _invoke_validate_hook(
    descriptor: SandboxProviderDescriptor,
    hook_config_view: Any,
    frozen_effective_options: Mapping[str, Any],
) -> None:
    hook_path = descriptor.validate_config
    if hook_path is None:
        return
    if not isinstance(hook_path, str) or not hook_path.strip():
        raise SandboxConfigValidationError(f"Sandbox provider descriptor '{descriptor.id}' has an invalid validate_config hook path.")

    from deerflow.reflection.resolvers import resolve_variable

    validator: Any = None
    resolve_error: str | None = None
    try:
        validator = resolve_variable(hook_path)
    except (Exception, SystemExit) as exc:
        # Never embed raw ``str(exc)``: import-time failures in third-party
        # modules can interpolate env vars or config secrets into error text.
        resolve_error = f"Failed to resolve sandbox config validator for provider '{descriptor.id}' ({hook_path!r}): {type(exc).__name__}."
    if resolve_error is not None:
        raise SandboxConfigValidationError(resolve_error)
    if not callable(validator):
        raise SandboxConfigValidationError(f"Resolved sandbox config validator for provider '{descriptor.id}' ({hook_path!r}) is not callable.")

    is_builtin_descriptor = any(builtin is descriptor for builtin in get_builtin_sandbox_descriptors())
    validation_error_msg: str | None = None
    try:
        result = validator(hook_config_view, frozen_effective_options)
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                try:
                    result.close()
                except Exception:
                    pass
            validation_error_msg = f"Sandbox provider config validator for '{descriptor.id}' returned an awaitable; validate_config hooks must be synchronous."
    except SandboxConfigValidationError as exc:
        # Built-in descriptors (e.g. AIO) are audited to emit path-only messages;
        # external hooks are downgraded to a generic secret-safe message because
        # SandboxConfigValidationError is public and callers could interpolate values.
        validation_error_msg = str(exc) if is_builtin_descriptor else f"Sandbox provider configuration validation failed for '{descriptor.id}'."
    except ValidationError as exc:
        if is_builtin_descriptor:
            locations = sorted({".".join(str(part) for part in err.get("loc", ())) or "sandbox" for err in exc.errors(include_input=False, include_url=False)})
            joined = ", ".join(locations) if locations else "sandbox"
            validation_error_msg = f"Sandbox provider configuration validation failed for '{descriptor.id}' at: {joined}."
        else:
            # External hooks may validate dicts keyed by user option values,
            # which Pydantic embeds into ``loc``; downgrade to a generic message.
            validation_error_msg = f"Sandbox provider configuration validation failed for '{descriptor.id}'."
    except (Exception, SystemExit):
        # Never let arbitrary hook exceptions or SystemExit escape with raw
        # config values/secrets; KeyboardInterrupt, GeneratorExit, and other
        # BaseExceptions intentionally continue to propagate.
        validation_error_msg = f"Sandbox provider configuration validation failed for '{descriptor.id}'."
    if validation_error_msg is not None:
        raise SandboxConfigValidationError(validation_error_msg)


def resolve_and_validate_sandbox_config(
    sandbox_config: SandboxConfig | Any,
    *,
    descriptor: SandboxProviderDescriptor | None = None,
) -> EffectiveSandboxBindingSpec:
    """Validate and normalize startup sandbox config into an immutable binding spec.

    Callback view contract: ``descriptor.resolve_capabilities`` and
    ``descriptor.validate_config`` each receive an independent, isolated view
    derived from the normalized configuration snapshot — a ``dict`` when
    *sandbox_config* is a ``Mapping``, or a ``SimpleNamespace`` otherwise — with
    ``use`` canonicalized, nested config submodels (such as ``network`` and
    ``mounts``) serialized as JSON-safe dicts/lists, consumed legacy keys moved
    into ``options``, and ``options`` reflecting post-translation
    ``effective_options``.

    Because this function may lazily import and invoke ``descriptor.validate_config``,
    callers (including host startup binding) must invoke it during synchronous
    startup or in a worker thread, never on the asyncio event loop.
    """
    if sandbox_config is None:
        raise SandboxConfigValidationError("Sandbox configuration must not be None.")
    if _is_mock_object(sandbox_config):
        raise SandboxConfigValidationError("Sandbox configuration must be a SandboxConfig, mapping, or namespace object.")

    from deerflow.config.sandbox_config import SandboxConfig

    all_declared_fields = set(SandboxConfig.model_fields)
    if isinstance(sandbox_config, Mapping):
        raw_use = sandbox_config.get("use")
    elif isinstance(sandbox_config, BaseModel):
        raw_use = getattr(sandbox_config, "use", None)
    elif not isinstance(sandbox_config, type) and hasattr(sandbox_config, "__dict__"):
        raw_use = _extract_object_attrs(sandbox_config, declared_fields=all_declared_fields).get("use")
    else:
        raise SandboxConfigValidationError("Sandbox configuration must be a SandboxConfig, mapping, or namespace object.")

    if not isinstance(raw_use, str):
        raise SandboxConfigValidationError("Invalid sandbox configuration: 'sandbox.use' must be a non-empty string.")
    normalized_use = raw_use.strip()
    if not normalized_use:
        raise SandboxConfigValidationError("Invalid sandbox configuration: 'sandbox.use' must not be blank.")

    descriptor, factory_path = _resolve_descriptor_and_factory(normalized_use, descriptor)

    comparable_declared_fields = all_declared_fields - {"use", "options"}
    (
        explicit_declared,
        explicit_declared_values,
        effective_declared_values,
        raw_extras,
        raw_options,
    ) = _extract_config_inputs(
        sandbox_config,
        sandbox_config_cls=SandboxConfig,
        normalized_use=normalized_use,
        all_declared_fields=all_declared_fields,
        comparable_declared_fields=comparable_declared_fields,
    )

    if descriptor is not None and descriptor.accepted_option_keys is not None:
        allowed_option_keys = descriptor.accepted_option_keys | set(descriptor.legacy_option_mappings.values())
        for key in sorted(raw_options):
            if key not in allowed_option_keys:
                raise SandboxConfigValidationError(f"Unknown sandbox option 'sandbox.options.{key}' for provider '{descriptor.id}'.")

    effective_options: dict[str, Any] = {}
    consumed_legacy_keys: set[str] = set()
    mapped_option_keys: set[str] = set()
    pending_warnings: list[tuple[str, tuple[Any, ...]]] = []

    if descriptor is not None and descriptor.legacy_option_mappings:
        mappings_by_option: dict[str, list[str]] = {}
        for legacy_key, option_key in descriptor.legacy_option_mappings.items():
            mappings_by_option.setdefault(option_key, []).append(legacy_key)

        for option_key in sorted(mappings_by_option):
            legacy_keys = sorted(mappings_by_option[option_key])
            option_set = option_key in raw_options
            set_legacy_keys = [key for key in legacy_keys if key in explicit_declared or key in raw_extras]
            if not option_set and not set_legacy_keys:
                continue

            # Select one deterministic normalization rule per destination option
            # so coercion and fingerprinting never depend on mapping insertion order.
            declared_sources = [key for key in legacy_keys if key in comparable_declared_fields]
            norm_field = declared_sources[0] if declared_sources else None

            def _normalize_for_dest(val: Any, _field: str | None = norm_field) -> Any:
                if _field is not None:
                    return _normalize_declared_field_value(SandboxConfig, normalized_use, _field, val)
                return val

            consumed_legacy_keys.update(legacy_keys)
            mapped_option_keys.add(option_key)

            if option_set and set_legacy_keys:
                option_value = _normalize_for_dest(raw_options[option_key])
                option_json = _canonical_json(option_value, field_path=f"sandbox.options.{option_key}")
                for legacy_key in set_legacy_keys:
                    raw_legacy = explicit_declared_values[legacy_key] if legacy_key in explicit_declared else raw_extras[legacy_key]
                    legacy_value = _normalize_for_dest(raw_legacy)
                    legacy_json = _canonical_json(legacy_value, field_path=f"sandbox.{legacy_key}")
                    if legacy_json != option_json:
                        raise SandboxConfigValidationError(f"Conflicting sandbox configuration: 'sandbox.{legacy_key}' and 'sandbox.options.{option_key}' are both set with different values.")
                    pending_warnings.append(("Both 'sandbox.%s' and 'sandbox.options.%s' are set to the same value; remove deprecated 'sandbox.%s'.", (legacy_key, option_key, legacy_key)))
                effective_options[option_key] = option_value
            elif set_legacy_keys:
                first_path: str | None = None
                first_json: str | None = None
                first_value: Any = None
                for legacy_key in set_legacy_keys:
                    raw_legacy = explicit_declared_values[legacy_key] if legacy_key in explicit_declared else raw_extras[legacy_key]
                    legacy_value = _normalize_for_dest(raw_legacy)
                    legacy_json = _canonical_json(legacy_value, field_path=f"sandbox.{legacy_key}")
                    if first_json is None:
                        first_path = f"sandbox.{legacy_key}"
                        first_json = legacy_json
                        first_value = legacy_value
                    elif legacy_json != first_json:
                        raise SandboxConfigValidationError(f"Conflicting sandbox configuration: '{first_path}' and 'sandbox.{legacy_key}' map to 'sandbox.options.{option_key}' with different values.")
                    pending_warnings.append(("Deprecated sandbox configuration key 'sandbox.%s' is mapped to 'sandbox.options.%s'; migrate to 'sandbox.options.%s'.", (legacy_key, option_key, option_key)))
                effective_options[option_key] = first_value
            else:
                option_value = _normalize_for_dest(raw_options[option_key])
                _canonical_json(option_value, field_path=f"sandbox.options.{option_key}")
                effective_options[option_key] = option_value

    if descriptor is not None:
        for key, value in raw_options.items():
            if key not in mapped_option_keys:
                effective_options[key] = value
        allowed_extra_keys = descriptor.accepted_legacy_extra_keys | set(descriptor.legacy_option_mappings.keys())
        for key in sorted(raw_extras):
            if key not in allowed_extra_keys:
                pending_warnings.append(("Unknown top-level sandbox configuration key 'sandbox.%s' for provider '%s'; remove unused keys or migrate provider-specific settings.", (key, descriptor.id)))
    else:
        effective_options.update(raw_options)

    # Validate & snapshot options, common fields, and extras BEFORE invoking
    # external code (capability resolvers or validate_config hooks) so neither
    # can see unserializable objects or mutate the resulting binding spec.
    normalized_options = {key: _normalize_for_canonical_json(effective_options[key], field_path=f"sandbox.options.{key}") for key in sorted(effective_options)}
    frozen_effective_options = _freeze_option_value(effective_options, field_path="sandbox.options")

    common_fields = comparable_declared_fields - consumed_legacy_keys
    common_dump = _dump_common_fields(
        sandbox_config,
        sandbox_config_cls=SandboxConfig,
        normalized_use=normalized_use,
        common_fields=common_fields,
        effective_declared_values=effective_declared_values,
    )
    normalized_common = {key: _normalize_for_canonical_json(common_dump[key], field_path=f"sandbox.{key}") for key in sorted(common_dump)}
    unconsumed_extras = {k: v for k, v in raw_extras.items() if k not in consumed_legacy_keys}
    normalized_extras = {key: _normalize_for_canonical_json(unconsumed_extras[key], field_path=f"sandbox.{key}") for key in sorted(unconsumed_extras)}
    frozen_common = _freeze_option_value(normalized_common, field_path="sandbox")
    frozen_unconsumed_extras = _freeze_option_value(unconsumed_extras, field_path="sandbox")

    # Derive two independent mutable views from the same normalized snapshot so
    # resolver and validator observe identical post-translation options and
    # neither callback can mutate the caller's input or each other's view.
    as_mapping = isinstance(sandbox_config, Mapping)
    resolver_config_view = _make_callback_config_view(
        as_mapping=as_mapping,
        factory_path=factory_path,
        frozen_common=frozen_common,
        frozen_unconsumed_extras=frozen_unconsumed_extras,
        frozen_effective_options=frozen_effective_options,
    )
    validator_config_view = _make_callback_config_view(
        as_mapping=as_mapping,
        factory_path=factory_path,
        frozen_common=frozen_common,
        frozen_unconsumed_extras=frozen_unconsumed_extras,
        frozen_effective_options=frozen_effective_options,
    )

    capabilities: Any = None
    capability_error: str | None = None
    try:
        capabilities = descriptor.resolve_capabilities(resolver_config_view) if descriptor is not None else resolve_sandbox_capabilities(resolver_config_view)
    except (Exception, SystemExit):
        # Never let arbitrary capability resolver exceptions or SystemExit
        # escape with raw config values/secrets; KeyboardInterrupt, GeneratorExit,
        # and other BaseExceptions intentionally continue to propagate.
        provider_label = descriptor.id if descriptor is not None else "sandbox"
        capability_error = f"Sandbox provider capability resolution failed for '{provider_label}'."
    if capability_error is not None:
        raise SandboxConfigValidationError(capability_error)
    capabilities = _validate_capabilities(capabilities)
    if is_local_namespace_module(factory_path.partition(":")[0]) and capabilities.supports_isolated_bash is not False:
        raise SandboxConfigValidationError("Built-in local sandbox provider must declare supports_isolated_bash=False.")

    if descriptor is not None:
        _invoke_validate_hook(descriptor, validator_config_view, frozen_effective_options)

    fingerprint_common = normalized_common
    if isinstance(normalized_common, dict) and normalized_common.get("ownership") is not None:
        fingerprint_common = dict(normalized_common)
        fingerprint_common["ownership"] = _canonicalize_ownership_for_fingerprint(normalized_common["ownership"])

    payload = {
        "factory_path": factory_path,
        "common": fingerprint_common,
        "legacy_extras": normalized_extras,
        "options": normalized_options,
    }
    encoded_payload: bytes | None = None
    try:
        canonical_payload = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        encoded_payload = canonical_payload.encode("utf-8")
    except (PydanticSerializationError, TypeError, ValueError, RecursionError, UnicodeEncodeError):
        encoded_payload = None
    if encoded_payload is None:
        raise SandboxConfigValidationError("Sandbox configuration is not JSON-serializable.")
    config_fingerprint = hashlib.sha256(encoded_payload).hexdigest()

    for message, args in pending_warnings:
        logger.warning(message, *args)

    return EffectiveSandboxBindingSpec(
        provider_id=descriptor.id if descriptor is not None else None,
        factory_path=factory_path,
        capabilities=capabilities,
        effective_options=frozen_effective_options,
        config_fingerprint=config_fingerprint,
    )


def _normalize_redis_url_for_comparison(raw_url: str | None) -> str | None:
    """Canonicalize semantically equivalent Redis URLs (host case, port, ``/0``, distinct query order).

    Keeps scheme case strict because ``redis-py``'s ``parse_url()`` only accepts
    lowercase ``redis`` / ``rediss``. Uses a stable sort by query parameter name
    only so distinct keys reorder canonically (``?b=2&a=1`` == ``?a=1&b=2``)
    while repeated keys keep their original order (``?db=1&db=2`` != ``?db=2&db=1``),
    matching redis-py's first-value semantics.
    """
    if raw_url is None:
        return None
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return raw_url
    scheme = raw_url.partition("://")[0] if "://" in raw_url else parts.scheme
    if scheme not in {"redis", "rediss"} or not parts.hostname:
        return raw_url
    # Preserve credentials verbatim while normalizing host case, IPv6 form, and numeric/default port 6379.
    userinfo, sep, hostport = parts.netloc.rpartition("@")
    host, colon, raw_port = hostport.rpartition(":") if ":" in hostport and not hostport.endswith("]") else (hostport, "", "")
    normalized_host = host.lower()
    if normalized_host.startswith("[") and normalized_host.endswith("]"):
        import ipaddress

        try:
            normalized_host = f"[{ipaddress.IPv6Address(normalized_host[1:-1])}]"
        except ValueError:
            pass
    if raw_port.isascii() and raw_port.isdigit():
        port_num = int(raw_port)
        normalized_port = "" if port_num == 6379 else f":{port_num}"
    else:
        normalized_port = f"{colon}{raw_port}"
    netloc = f"{userinfo}{sep}{normalized_host}{normalized_port}"
    stripped_path = parts.path.rstrip("/")
    if stripped_path in {"", "/0"}:
        path = "/0"
    elif stripped_path.startswith("/") and stripped_path[1:].isascii() and stripped_path[1:].isdigit():
        path = stripped_path
    else:
        path = parts.path
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True), key=lambda pair: pair[0])) if parts.query else ""
    return urlunsplit((scheme, netloc, path, query, parts.fragment))


def _canonicalize_cluster_nodes(nodes: Any) -> list[str]:
    """Canonicalize Redis Cluster node addresses (IPv6 expansion, host case, port, order)."""
    from deerflow.config.sandbox_config import parse_cluster_node

    canonical: list[str] = []
    for node in nodes:
        if not isinstance(node, str):
            canonical.append(str(node))
            continue
        try:
            host, port = parse_cluster_node(node)
            host_lower = host.lower()
            canonical.append(f"[{host_lower}]:{port}" if ":" in host_lower else f"{host_lower}:{port}")
        except ValueError:
            canonical.append(node.lower())
    return sorted(canonical)


def _canonicalize_ownership_for_fingerprint(ownership: Any) -> Any:
    """Normalize equivalent explicit ``sandbox.ownership`` Redis settings for binding equality."""
    if not isinstance(ownership, Mapping):
        return ownership
    canonical = dict(ownership)
    if canonical.get("type") == "redis":
        raw_url = canonical.get("redis_url")
        if isinstance(raw_url, str):
            canonical["redis_url"] = _normalize_redis_url_for_comparison(raw_url)
        raw_nodes = canonical.get("redis_cluster_nodes")
        if isinstance(raw_nodes, list):
            canonical["redis_cluster_nodes"] = _canonicalize_cluster_nodes(raw_nodes)
    return canonical


__all__ = [
    "EffectiveSandboxBindingSpec",
    "SandboxConfigValidationError",
    "resolve_and_validate_sandbox_config",
]
