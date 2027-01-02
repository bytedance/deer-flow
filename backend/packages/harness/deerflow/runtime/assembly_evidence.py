"""Host-owned, bounded evidence from the actual assembly, before graph execution."""

import hashlib
import hmac
import json
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict

from deerflow_extension_api import AgentAssemblyDescriptor

from deerflow.runtime.assembly_comparison import (
    ASSEMBLY_COMPARISON_KEY_ENV_VAR,
    ASSEMBLY_COMPARISON_KEY_FILE_ENV_VAR,
    ASSEMBLY_COMPARISON_KEY_ID_ENV_VAR,
    MAX_COMPARISON_KEY_FILE_BYTES,
    MIN_COMPARISON_KEY_BYTES,
    AssemblyComparisonKeyError,
    AssemblyComparisonResult,
    ComparableAssemblyKeyConfig,
    _project_comparable_assembly,
    compare_assembly_evidence,
    get_comparable_assembly_key_config,
    load_comparable_assembly_key_config,
    reset_comparable_assembly_key_config,
)

EVIDENCE_KEY = "deerflow_assembly_evidence"
_UNSET = object()
_capture = ContextVar("capture_run_assembly", default=False)
_key = secrets.token_bytes(32)


def capture_requested():
    return _capture.get()


@contextmanager
def capture_assembly():
    token = _capture.set(True)
    try:
        yield
    finally:
        _capture.reset(token)


def _digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()
    return hmac.new(_key, raw, hashlib.sha256).hexdigest()


def project_assembly_evidence(descriptor, *, thread_id, run_id, key_config=_UNSET):
    """Project run-bound evidence. An explicit None bypasses operator opt-in."""
    if key_config is not _UNSET and key_config is not None and not isinstance(key_config, ComparableAssemblyKeyConfig):
        raise TypeError("key_config must be a ComparableAssemblyKeyConfig or None")
    if not isinstance(descriptor, AgentAssemblyDescriptor):
        return None
    if key_config is _UNSET:
        key_config = get_comparable_assembly_key_config()
    try:
        proof = _build_proof(descriptor, thread_id, run_id, key_config)
        size = len(json.dumps(proof, allow_nan=False).encode("utf-8"))
    except Exception:
        # Serialization and provider hooks can attach raw inputs to exceptions.
        # Leave the handler before raising so even __context__ stays clean.
        pass
    else:
        if size > 8000:
            raise ValueError("Assembly evidence limit")
        return proof
    raise ValueError("Cannot project assembly evidence")


def _build_proof(descriptor, thread_id, run_id, key_config):
    # Do not expose arbitrary provider kwargs, middleware parameters, prompts,
    # URLs, headers or credentials. Keyed versions cover them without raw data.
    parameters = {
        key: value
        for key, value in descriptor.model_parameters.items()
        if key in {"temperature", "top_p", "top_k", "max_tokens", "max_completion_tokens", "seed", "frequency_penalty", "presence_penalty"} and type(value) in (bool, int, float)
    }
    proof = {
        "schema_version": 1,
        "source": "host_assembly",
        "thread_id": thread_id,
        "run_id": run_id,
        "agent": descriptor.agent_name if type(descriptor.agent_name) is str else None,
        "model": descriptor.effective_model if type(descriptor.effective_model) is str else None,
        "parameters": parameters,
        "model_version": _digest([descriptor.model_parameters, descriptor.thinking_enabled, descriptor.reasoning_effort]),
        "instructions_version": _digest(descriptor.base_prompt_hash),
        "tools_version": _digest([asdict(t) for t in descriptor.tools] + [list(descriptor.deferred_tool_names)]),
        "skills_version": _digest([list(descriptor.enabled_skills), descriptor.effective_policies.get("skill_catalog_hash")]),
        "policy_version": _digest([asdict(m) for m in descriptor.middlewares] + [descriptor.effective_policies]),
    }
    proof["version"] = _digest({k: v for k, v in proof.items() if k not in ("thread_id", "run_id")})
    if key_config is not None:
        proof["comparable_assembly"] = _project_comparable_assembly(descriptor, key_config)
    return proof


__all__ = [
    "ASSEMBLY_COMPARISON_KEY_ENV_VAR",
    "ASSEMBLY_COMPARISON_KEY_FILE_ENV_VAR",
    "ASSEMBLY_COMPARISON_KEY_ID_ENV_VAR",
    "EVIDENCE_KEY",
    "MAX_COMPARISON_KEY_FILE_BYTES",
    "MIN_COMPARISON_KEY_BYTES",
    "AssemblyComparisonKeyError",
    "AssemblyComparisonResult",
    "ComparableAssemblyKeyConfig",
    "capture_assembly",
    "capture_requested",
    "compare_assembly_evidence",
    "get_comparable_assembly_key_config",
    "load_comparable_assembly_key_config",
    "project_assembly_evidence",
    "reset_comparable_assembly_key_config",
]
