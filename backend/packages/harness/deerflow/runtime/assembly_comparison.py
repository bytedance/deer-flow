"""Operator-keyed comparison of host-recorded agent assemblies across processes."""

import base64
import hashlib
import hmac
import json
import math
import os
import re
import stat
import threading
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from deerflow_extension_api import AgentAssemblyDescriptor

ASSEMBLY_COMPARISON_KEY_ENV_VAR = "DEER_FLOW_ASSEMBLY_COMPARISON_KEY"
ASSEMBLY_COMPARISON_KEY_FILE_ENV_VAR = "DEER_FLOW_ASSEMBLY_COMPARISON_KEY_FILE"
ASSEMBLY_COMPARISON_KEY_ID_ENV_VAR = "DEER_FLOW_ASSEMBLY_COMPARISON_KEY_ID"
MAX_COMPARISON_KEY_FILE_BYTES = 4096
MIN_COMPARISON_KEY_BYTES = 32

_ENV_NAMES = (ASSEMBLY_COMPARISON_KEY_ENV_VAR, ASSEMBLY_COMPARISON_KEY_FILE_ENV_VAR, ASSEMBLY_COMPARISON_KEY_ID_ENV_VAR)
_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_HEX = re.compile(r"[0-9a-fA-F]+")
_BASE64 = re.compile(r"(?:[A-Za-z0-9+/]+|[A-Za-z0-9_-]+)={0,2}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SCHEMA_VERSION = 1
_ALGORITHM = "hmac-sha256"
_COMPONENTS = ("instructions", "model", "policy", "skills", "tools")


class AssemblyComparisonKeyError(ValueError):
    """Invalid operator configuration. Diagnostics must never quote the input."""


def _shares_key_material(key_id: str, secret: str) -> bool:
    # Slide over the bounded public label to catch fragments even inside a longer ID.
    width = 16
    label, material = key_id.lower(), secret.lower()
    return any(label[i : i + width] in material for i in range(len(label) - width + 1))


@dataclass(frozen=True, slots=True)
class ComparableAssemblyKeyConfig:
    key_id: str
    source: Literal["env", "file"]
    _key: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self._key, bytes) or len(self._key) < MIN_COMPARISON_KEY_BYTES:
            raise AssemblyComparisonKeyError("Assembly comparison requires at least 32 decoded key bytes")
        if type(self.source) is not str or self.source not in ("env", "file") or type(self.key_id) is not str or not _KEY_ID.fullmatch(self.key_id):
            raise AssemblyComparisonKeyError("Invalid assembly comparison key source or ID")
        if _shares_key_material(self.key_id, self._key.decode("ascii", errors="replace")) or _shares_key_material(self.key_id, self._key.hex()):
            raise AssemblyComparisonKeyError("Invalid assembly comparison key ID")
        counts = Counter(self._key)
        entropy = -sum(p * math.log2(p) for p in (count / len(self._key) for count in counts.values()))
        if len(counts) < 10 or entropy < 3.0 or any(self._key[period:] == self._key[:-period] for period in range(1, 9)):
            raise AssemblyComparisonKeyError("Assembly comparison requires a high-entropy key")

    def digest(self, domain: str, payload: bytes) -> str:
        if not isinstance(domain, str) or not domain.isascii() or not isinstance(payload, bytes):
            raise TypeError("Assembly comparison requires an ASCII domain and bytes payload")
        message = b"deerflow-assembly-comparison-v1\x00" + domain.encode("ascii") + b"\x00" + payload
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()


def _read_key_file(path: Path) -> str:
    try:
        # Follow Secret volume symlinks. Check before opening (e.g. FIFOs),
        # then check the actual open file in case the mount changed.
        if not stat.S_ISREG(path.stat().st_mode):
            raise AssemblyComparisonKeyError("Assembly comparison key must be a regular file")
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o007):
                raise AssemblyComparisonKeyError("Assembly comparison requires a regular key file with no world permissions")
            data = stream.read(MAX_COMPARISON_KEY_FILE_BYTES + 1)
        if not data or len(data) > MAX_COMPARISON_KEY_FILE_BYTES:
            raise AssemblyComparisonKeyError("Assembly comparison key file must contain 1 to 4096 bytes")
        return data.decode("utf-8-sig").strip()
    except AssemblyComparisonKeyError:
        raise
    except (OSError, ValueError):
        pass
    # Raise outside the handler so the path or file bytes cannot survive in __context__.
    raise AssemblyComparisonKeyError("Cannot read assembly comparison key file as UTF-8")


def _decode_base64(text: str) -> bytes | None:
    if not _BASE64.fullmatch(text):
        return None
    if "=" in text and len(text) % 4:
        return None
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except ValueError:
        return None


def _decode_key(text: str, key_id: str) -> bytes:
    prefix, separator, value = text.partition(":")
    if not separator or prefix not in ("raw", "hex", "base64", "b64"):
        prefix, value = "", text
    # A format prefix must not hide a copy of the secret in the public ID.
    if not value or value.lower() in key_id.lower() or _shares_key_material(key_id, text):
        raise AssemblyComparisonKeyError("Invalid assembly comparison key or public ID")
    if prefix in ("", "hex") and len(value) % 2 == 0 and _HEX.fullmatch(value):
        return bytes.fromhex(value)
    if prefix == "hex":
        raise AssemblyComparisonKeyError("Invalid hexadecimal assembly comparison key")
    if prefix in ("base64", "b64") or (not prefix and len(value) >= 43):
        decoded = _decode_base64(value)
        if decoded is not None:
            return decoded
        if prefix:
            raise AssemblyComparisonKeyError("Invalid base64 assembly comparison key")
    try:
        return value.encode("utf-8")
    except UnicodeError:
        pass
    raise AssemblyComparisonKeyError("Invalid UTF-8 assembly comparison key")


def load_comparable_assembly_key_config(environ: Mapping[str, str] | None = None) -> ComparableAssemblyKeyConfig | None:
    """Read and validate a fresh snapshot. File-backed keys require off-loop loading."""
    env = os.environ if environ is None else environ
    raw, filename, key_id = (env.get(name) for name in _ENV_NAMES)
    if raw is None and filename is None and key_id is None:
        return None
    if any(value is not None and type(value) is not str for value in (raw, filename, key_id)):
        raise AssemblyComparisonKeyError("Assembly comparison settings must be strings")
    if any(value is not None and not value.strip() for value in (raw, filename, key_id)):
        raise AssemblyComparisonKeyError("Assembly comparison settings cannot be blank")
    if key_id is None or (raw is None) == (filename is None):
        raise AssemblyComparisonKeyError("Set exactly one assembly comparison key source and a key ID")
    key_id = key_id.strip()
    if not _KEY_ID.fullmatch(key_id):
        raise AssemblyComparisonKeyError("Invalid assembly comparison key ID")
    if raw is not None:
        return ComparableAssemblyKeyConfig(key_id, "env", _decode_key(raw.strip(), key_id))
    assert filename is not None
    return ComparableAssemblyKeyConfig(key_id, "file", _decode_key(_read_key_file(Path(filename.strip())), key_id))


_cache_lock = threading.Lock()
_cached_environment: dict[str, str] | None = None
_cached_config: ComparableAssemblyKeyConfig | None = None


def get_comparable_assembly_key_config() -> ComparableAssemblyKeyConfig | None:
    """Cache one validated environment snapshot until rotation or explicit reset."""
    global _cached_environment, _cached_config
    with _cache_lock:
        snapshot = {name: value for name in _ENV_NAMES if (value := os.environ.get(name)) is not None}
        if snapshot != _cached_environment:
            _cached_config = load_comparable_assembly_key_config(snapshot)
            _cached_environment = snapshot
        return _cached_config


def reset_comparable_assembly_key_config() -> None:
    global _cached_environment, _cached_config
    with _cache_lock:
        _cached_environment = _cached_config = None


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _omitted_fields(descriptor: AgentAssemblyDescriptor) -> list[str]:
    missing = []
    for name in ("effective_model", "base_prompt_hash"):
        value = getattr(descriptor, name)
        if not isinstance(value, str) or not value.strip():
            missing.append(name)
    if descriptor.enabled_skills and not descriptor.effective_policies.get("skill_catalog_hash"):
        missing.append("skill_catalog_hash")
    if descriptor.effective_policies.get("skill_content_incomplete") is True:
        missing.append("skill_content")
    # Only descriptors without a builder verdict need the legacy collector heuristic.
    declaration_incomplete = descriptor.effective_policies.get("middleware_policy_declaration_incomplete")
    if not isinstance(declaration_incomplete, bool):
        declaration_incomplete = any(len(m.policy_parameters) == 1 and isinstance(m.policy_parameters.get("error"), str) and bool(m.policy_parameters["error"]) for m in descriptor.middlewares)
    if declaration_incomplete is True:
        missing.append("middleware_policy_declaration")
    return sorted(missing)


def _project_comparable_assembly(descriptor: AgentAssemblyDescriptor, key_config: ComparableAssemblyKeyConfig) -> dict[str, Any]:
    tools = sorted(descriptor.tools, key=lambda t: (t.name, t.source, t.description_hash, t.schema_hash, t.mcp_server or "", t.mcp_transport or ""))
    policies = dict(descriptor.effective_policies)
    prompt_template_id = policies.pop("prompt_template_id", None)
    skill_catalog_hash = policies.pop("skill_catalog_hash", None)
    skill_content_incomplete = policies.pop("skill_content_incomplete", None)
    inputs = {
        "model": {
            "effective_model": descriptor.effective_model,
            "model_parameters": descriptor.model_parameters,
            "thinking_enabled": descriptor.thinking_enabled,
            "reasoning_effort": descriptor.reasoning_effort,
        },
        "instructions": {"base_prompt_hash": descriptor.base_prompt_hash, "prompt_template_id": prompt_template_id},
        "tools": {"tools": [asdict(t) for t in tools], "deferred_tool_names": sorted(descriptor.deferred_tool_names)},
        "skills": {"enabled_skills": sorted(descriptor.enabled_skills), "skill_catalog_hash": skill_catalog_hash},
        "policy": {
            "namespace": descriptor.namespace,
            "agent_name": descriptor.agent_name,
            "middlewares": [asdict(m) for m in descriptor.middlewares],
            "effective_policies": policies,
        },
    }
    if skill_content_incomplete is True:
        inputs["skills"]["skill_content_incomplete"] = True
    # Validate every component before the descriptor's more permissive JSON encoder runs.
    components = {name: key_config.digest(name, _canonical_bytes(value)) for name, value in inputs.items()}
    omitted = _omitted_fields(descriptor)
    overall = {"descriptor_fingerprint": descriptor.fingerprint, "components": components, "omitted_fields": omitted}
    return {
        "schema_version": _SCHEMA_VERSION,
        "algorithm": _ALGORITHM,
        "key_id": key_config.key_id,
        "overall_id": key_config.digest("overall", _canonical_bytes(overall)),
        "components": components,
        "omitted_fields": omitted,
    }


@dataclass(frozen=True)
class AssemblyComparisonResult:
    status: Literal["equivalent", "different", "incomparable"]
    reasons: tuple[str, ...]
    left_key_id: str | None
    right_key_id: str | None
    schema_version: int | None
    changed_components: tuple[str, ...]
    unchanged_components: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reasons": list(self.reasons),
            "left_key_id": self.left_key_id,
            "right_key_id": self.right_key_id,
            "schema_version": self.schema_version,
            "changed_components": list(self.changed_components),
            "unchanged_components": list(self.unchanged_components),
        }


def _valid_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def compare_assembly_evidence(left: Mapping[str, Any] | None, right: Mapping[str, Any] | None) -> AssemblyComparisonResult:
    """Compare two run proofs without access to the comparison key or the raw assembly."""
    left_id = right_id = version = None
    changed = unchanged = ()

    def incomparable(*reasons: str) -> AssemblyComparisonResult:
        return AssemblyComparisonResult("incomparable", reasons, left_id, right_id, version, changed, unchanged)

    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        return incomparable("invalid_evidence_shape")
    if "comparable_assembly" not in left or "comparable_assembly" not in right:
        return incomparable("missing_comparable_evidence")
    a, b = left["comparable_assembly"], right["comparable_assembly"]
    if not isinstance(a, Mapping) or not isinstance(b, Mapping):
        return incomparable("invalid_comparable_evidence")
    for block in (a, b):
        if type(block.get("schema_version")) is not int or not isinstance(block.get("algorithm"), str):
            return incomparable("invalid_comparable_evidence")
        if type(block.get("key_id")) is not str or not _KEY_ID.fullmatch(block["key_id"]):
            return incomparable("invalid_comparable_evidence")
    left_id, right_id = a["key_id"], b["key_id"]
    if a["schema_version"] != b["schema_version"]:
        return incomparable("schema_version_mismatch")
    version = a["schema_version"]
    if a["algorithm"] != b["algorithm"]:
        return incomparable("algorithm_mismatch")
    if left_id != right_id:
        return incomparable("key_id_mismatch")
    if version != _SCHEMA_VERSION:
        return incomparable("unsupported_schema_version")
    if a["algorithm"] != _ALGORITHM:
        return incomparable("unsupported_algorithm")

    for block in (a, b):
        components = block.get("components")
        if not isinstance(components, Mapping):
            return incomparable("invalid_comparable_evidence")
        if any(name not in components for name in _COMPONENTS):
            return incomparable("missing_component")
        if len(components) != len(_COMPONENTS) or not all(_valid_digest(components[name]) for name in _COMPONENTS):
            return incomparable("invalid_comparable_evidence")

    matches = {name: hmac.compare_digest(a["components"][name], b["components"][name]) for name in _COMPONENTS}
    changed = tuple(name for name, same in matches.items() if not same)
    unchanged = tuple(name for name, same in matches.items() if same)
    for block in (a, b):
        omitted = block.get("omitted_fields")
        if not _valid_digest(block.get("overall_id")) or not isinstance(omitted, list) or not all(isinstance(name, str) and name for name in omitted):
            return incomparable("invalid_comparable_evidence")
    if set(a["omitted_fields"]) != set(b["omitted_fields"]):
        return incomparable("omitted_fields_mismatch", "incomplete_assembly_evidence")
    if a["omitted_fields"]:
        return incomparable("incomplete_assembly_evidence")
    same_overall = hmac.compare_digest(a["overall_id"], b["overall_id"])
    if changed or not same_overall:
        reason = "component_mismatch" if changed else "overall_id_mismatch"
        return AssemblyComparisonResult("different", (reason,), left_id, right_id, version, changed, unchanged)
    return AssemblyComparisonResult("equivalent", (), left_id, right_id, version, changed, unchanged)


__all__ = [
    "ASSEMBLY_COMPARISON_KEY_ENV_VAR",
    "ASSEMBLY_COMPARISON_KEY_FILE_ENV_VAR",
    "ASSEMBLY_COMPARISON_KEY_ID_ENV_VAR",
    "MAX_COMPARISON_KEY_FILE_BYTES",
    "MIN_COMPARISON_KEY_BYTES",
    "AssemblyComparisonKeyError",
    "AssemblyComparisonResult",
    "ComparableAssemblyKeyConfig",
    "compare_assembly_evidence",
    "get_comparable_assembly_key_config",
    "load_comparable_assembly_key_config",
    "reset_comparable_assembly_key_config",
]
