"""Cross-process assembly identity, opt-in validation and fail-closed comparison."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from deerflow_extension_api import AgentAssemblyDescriptor, MiddlewareDescriptor, ToolDescriptor
from support.symlinks import symlink_or_skip

from deerflow.runtime import RunManager
from deerflow.runtime.assembly_evidence import (
    ASSEMBLY_COMPARISON_KEY_ENV_VAR,
    ASSEMBLY_COMPARISON_KEY_FILE_ENV_VAR,
    ASSEMBLY_COMPARISON_KEY_ID_ENV_VAR,
    EVIDENCE_KEY,
    AssemblyComparisonKeyError,
    compare_assembly_evidence,
    get_comparable_assembly_key_config,
    load_comparable_assembly_key_config,
    project_assembly_evidence,
    reset_comparable_assembly_key_config,
)
from deerflow.runtime.runs.store.memory import MemoryRunStore

KEY = ASSEMBLY_COMPARISON_KEY_ENV_VAR
FILE = ASSEMBLY_COMPARISON_KEY_FILE_ENV_VAR
ID = ASSEMBLY_COMPARISON_KEY_ID_ENV_VAR
KEY_BYTES = bytes(range(32))
SECRET = KEY_BYTES.hex()
KEY_ID = "test/replica:2026-1.v2"
COMPONENTS = ("instructions", "model", "policy", "skills", "tools")
POLICIES = {"prompt_template_id": "lead", "skill_catalog_hash": "catalog", "limit": 5}
STACK = (MiddlewareDescriptor("First", "host", {"limit": 4}), MiddlewareDescriptor("Second", "plugin", {"probed": True}, "extension"))
TOOLS = (ToolDescriptor("z", "desc", "schema", "builtin"), ToolDescriptor("a", "desc", "schema", "mcp", "catalog", "stdio"))
DESCRIPTOR = AgentAssemblyDescriptor(
    namespace="host",
    agent_name="reviewer",
    requested_model="alias",
    effective_model="model",
    model_parameters={"temperature": 0.2, "provider": "example"},
    thinking_enabled=False,
    reasoning_effort="low",
    base_prompt_hash="prompt",
    tools=TOOLS,
    middlewares=STACK,
    deferred_tool_names=("write", "read"),
    enabled_skills=("travel", "review"),
    effective_policies=POLICIES,
    build={"version": 1},
)


@pytest.fixture(autouse=True)
def isolate_settings(monkeypatch):
    for name in (KEY, FILE, ID):
        monkeypatch.delenv(name, raising=False)
    reset_comparable_assembly_key_config()
    try:
        yield
    finally:
        reset_comparable_assembly_key_config()


def _config(secret=SECRET, key_id=KEY_ID):
    return load_comparable_assembly_key_config({KEY: secret, ID: key_id})


def _proof(descriptor=DESCRIPTOR, **changes):
    return project_assembly_evidence(replace(descriptor, **changes), thread_id="thread", run_id="run", key_config=_config())


def _build(*, skills=(), middlewares=(), tools=(), policies=None):
    from deerflow.agents.assembly_descriptor import build_assembly_descriptor

    return build_assembly_descriptor(
        namespace="host",
        agent_name="reviewer",
        requested_model=None,
        effective_model="model",
        model_config=None,
        thinking_enabled=False,
        reasoning_effort=None,
        rendered_base_prompt="prompt",
        tools=list(tools),
        middlewares=list(middlewares),
        deferred_names=frozenset(),
        enabled_skills=list(skills),
        effective_policies=policies or {},
    )


def _key_file(tmp_path, data=SECRET.encode()):
    path = tmp_path / "key"
    path.write_bytes(data)
    path.chmod(0o600)
    return path


@pytest.mark.parametrize("source", ["env", "file"])
def test_independent_processes_share_only_comparable_identity(tmp_path, source):
    env = {**os.environ, ID: KEY_ID}
    if source == "env":
        env[KEY] = SECRET
    else:
        env[FILE] = str(_key_file(tmp_path))
    script = f"""
import json
from deerflow_extension_api import AgentAssemblyDescriptor, MiddlewareDescriptor, ToolDescriptor
from deerflow.runtime.assembly_evidence import project_assembly_evidence
proof = project_assembly_evidence({DESCRIPTOR!r}, thread_id="thread", run_id="run")
print(json.dumps(proof))
"""

    def sample():
        process = subprocess.run([sys.executable, "-c", script], env=env, check=True, capture_output=True, text=True, timeout=120)
        return json.loads(process.stdout)

    left, right = sample(), sample()
    assert left["version"] != right["version"]
    assert left["comparable_assembly"] == right["comparable_assembly"] == _proof()["comparable_assembly"]
    assert compare_assembly_evidence(left, right).status == "equivalent"


def test_opt_out_preserves_all_legacy_fields_and_local_versions(monkeypatch):
    monkeypatch.setenv("DEER_FLOW_CREDENTIALS_KEY", SECRET)
    monkeypatch.setenv("AUTH_JWT_SECRET", SECRET)
    assert get_comparable_assembly_key_config() is None
    before = project_assembly_evidence(DESCRIPTOR, thread_id="thread", run_id="run")
    assert set(before) == {
        "schema_version",
        "source",
        "thread_id",
        "run_id",
        "agent",
        "model",
        "parameters",
        "model_version",
        "instructions_version",
        "tools_version",
        "skills_version",
        "policy_version",
        "version",
    }
    assert before["parameters"] == {"temperature": 0.2}
    monkeypatch.setenv(KEY, SECRET)
    monkeypatch.setenv(ID, KEY_ID)
    after = project_assembly_evidence(DESCRIPTOR, thread_id="thread", run_id="run")
    assert after.pop("comparable_assembly") == _proof()["comparable_assembly"]
    assert before == after == project_assembly_evidence(DESCRIPTOR, thread_id="thread", run_id="run", key_config=None)
    result = compare_assembly_evidence(before, after)
    assert result.status == "incomparable" and result.reasons == ("missing_comparable_evidence",)


def test_identity_matches_domain_and_fingerprint_contract():
    proof = _proof()
    block = proof["comparable_assembly"]
    assert set(block) == {"key_id", "algorithm", "schema_version", "components", "overall_id", "omitted_fields"}
    assert block["key_id"] == KEY_ID and block["algorithm"] == "hmac-sha256" and block["schema_version"] == 1
    assert block["omitted_fields"] == []
    assert tuple(sorted(block["components"])) == COMPONENTS
    assert len(json.dumps(proof, allow_nan=False).encode()) <= 8000
    assert block["overall_id"] != proof["version"]
    assert _config().digest("model", b"same") != _config().digest("policy", b"same")
    payload = {"descriptor_fingerprint": DESCRIPTOR.fingerprint, "components": block["components"], "omitted_fields": []}
    message = b"deerflow-assembly-comparison-v1\x00overall\x00" + json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    assert block["overall_id"] == hmac.new(KEY_BYTES, message, hashlib.sha256).hexdigest()


def test_explicit_key_config_rejects_raw_values_without_echoing_them():
    for value in (SECRET, {KEY: SECRET}, False):
        with pytest.raises(TypeError) as exc:
            project_assembly_evidence(DESCRIPTOR, thread_id="thread", run_id="run", key_config=value)
        assert str(exc.value) == "key_config must be a ComparableAssemblyKeyConfig or None"
        assert SECRET not in repr(exc.value)


def test_comparison_result_round_trips_through_json():
    result = compare_assembly_evidence(_proof(), _proof(effective_model="another"))
    payload = result.to_dict()
    assert payload["reasons"] == ["component_mismatch"]
    assert payload["changed_components"] == ["model"]
    assert payload["unchanged_components"] == ["instructions", "policy", "skills", "tools"]
    assert json.loads(json.dumps(payload, allow_nan=False)) == payload


def test_incidental_order_alias_build_and_run_binding_are_excluded():
    permuted = replace(
        DESCRIPTOR,
        tools=TOOLS[::-1],
        enabled_skills=DESCRIPTOR.enabled_skills[::-1],
        deferred_tool_names=DESCRIPTOR.deferred_tool_names[::-1],
        requested_model="other",
        build={"git_commit": "changed"},
        model_parameters=dict(reversed(DESCRIPTOR.model_parameters.items())),
    )
    left = _proof()
    right = project_assembly_evidence(permuted, thread_id="other", run_id="other", key_config=_config())
    assert left["comparable_assembly"] == right["comparable_assembly"]
    result = compare_assembly_evidence(left, right)
    assert result.status == "equivalent" and not result.reasons and not result.changed_components
    assert result.unchanged_components == COMPONENTS


def test_tool_component_breaks_ties_for_duplicate_names():
    twins = (TOOLS[1], replace(TOOLS[1], mcp_transport="http"), replace(TOOLS[1], source="builtin"))
    a, b = (_proof(tools=tools)["comparable_assembly"] for tools in (twins, twins[::-1]))
    assert a["components"]["tools"] == b["components"]["tools"]


def test_builtin_policy_probe_remains_comparable():
    from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
    from deerflow.agents.middlewares.title_middleware import TitleMiddleware

    descriptor = _build(middlewares=[TitleMiddleware(), ClarificationMiddleware()])
    assert descriptor.middlewares[1].policy_parameters["probed"] is True
    proof = _proof(descriptor)
    assert proof["comparable_assembly"]["omitted_fields"] == []
    assert compare_assembly_evidence(proof, proof).status == "equivalent"


def test_matching_catalogs_cannot_substitute_for_missing_skill_content(tmp_path):
    def build(directory):
        skill = SimpleNamespace(name="review", description="Review", skill_file=tmp_path / directory / "SKILL.md")
        return _build(skills=[skill])

    left, right = build("one"), build("two")
    assert left.effective_policies["skill_catalog_hash"] == right.effective_policies["skill_catalog_hash"]
    a, b = _proof(left), _proof(right)
    assert a["comparable_assembly"]["omitted_fields"] == b["comparable_assembly"]["omitted_fields"] == ["skill_content"]
    result = compare_assembly_evidence(a, b)
    assert result.status == "incomparable" and result.reasons == ("incomplete_assembly_evidence",)
    assert result.changed_components == ()


@pytest.mark.parametrize("other_skill", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_one_unreadable_skill_only_affects_skills(tmp_path, other_skill, missing):
    path = tmp_path / "SKILL.md"
    skills = [SimpleNamespace(name="review", skill_file=path)]
    if other_skill:
        other = tmp_path / "other" / "SKILL.md"
        other.parent.mkdir()
        other.write_bytes(b"Other instructions")
        skills.insert(0, SimpleNamespace(name="other", skill_file=other))
    path.write_bytes(b"Review instructions")
    complete = _proof(_build(skills=skills))
    if missing:
        path.unlink()
    else:
        path.write_bytes(b"\xff")
    incomplete = _proof(_build(skills=skills))
    assert complete["comparable_assembly"]["omitted_fields"] == []
    assert incomplete["comparable_assembly"]["omitted_fields"] == ["skill_content"]
    result = compare_assembly_evidence(complete, incomplete)
    assert result.status == "incomparable" and result.reasons == ("omitted_fields_mismatch", "incomplete_assembly_evidence")
    assert result.changed_components == ("skills",)


@pytest.mark.parametrize("body", [None, b"", b"Instructions", b"\xef\xbb\xbfInstructions"])
def test_complete_builder_clears_stale_omissions_without_changing_identity(tmp_path, body):
    skills = []
    if body is not None:
        path = tmp_path / "SKILL.md"
        path.write_bytes(body)
        skills.append(SimpleNamespace(name="review", skill_file=path))
    stale = {"skill_content_incomplete": True, "middleware_policy_declaration_incomplete": True}
    descriptor = _build(skills=skills, policies=stale)
    assert set(descriptor.effective_policies) == {"skill_catalog_hash", "prompt_template_id"}
    assert descriptor.fingerprint == _build(skills=skills).fingerprint
    proof = _proof(descriptor)
    assert proof["comparable_assembly"]["omitted_fields"] == []
    assert compare_assembly_evidence(proof, proof).status == "equivalent"


def test_skill_content_marker_alone_belongs_to_skills():
    baseline = _proof()
    incomplete = _proof(effective_policies={**POLICIES, "skill_content_incomplete": True})
    assert compare_assembly_evidence(baseline, incomplete).changed_components == ("skills",)
    for value in (False, "true", 1):
        block = _proof(effective_policies={**POLICIES, "skill_content_incomplete": value})["comparable_assembly"]
        assert block["omitted_fields"] == []
        assert block["components"] == baseline["comparable_assembly"]["components"]


@pytest.mark.parametrize("policy", [{"error": "retry", "attempts": 3}, {"error": "retry"}, {"error": "RuntimeError"}])
def test_successful_error_option_is_comparable_even_when_wrapped(policy):
    declare = Mock(return_value=policy)
    wrapper = SimpleNamespace(inner=SimpleNamespace(release_policy_parameters=declare), source="extension")
    descriptor = _build(middlewares=[wrapper], policies={"middleware_policy_declaration_incomplete": True})
    declare.assert_called_once_with()
    assert descriptor.middlewares[0].extension == "extension"
    assert descriptor.middlewares[0].policy_parameters == policy
    if len(policy) == 1:
        assert descriptor.effective_policies["middleware_policy_declaration_incomplete"] is False
    else:
        assert "middleware_policy_declaration_incomplete" not in descriptor.effective_policies
    proof = _proof(descriptor)
    assert proof["comparable_assembly"]["omitted_fields"] == []
    assert compare_assembly_evidence(proof, proof).status == "equivalent"


@pytest.mark.parametrize("raises", [True, False])
def test_failed_declaration_takes_precedence_over_successful_error_option(raises):
    declare = Mock(side_effect=RuntimeError) if raises else Mock(return_value=["bad"])
    failed = SimpleNamespace(release_policy_parameters=declare)
    valid = SimpleNamespace(release_policy_parameters=lambda: {"error": "retry"})
    descriptor = _build(middlewares=[failed, valid], policies={"middleware_policy_declaration_incomplete": False})
    declare.assert_called_once_with()
    assert descriptor.middlewares[0].policy_parameters == {"error": "RuntimeError" if raises else "NonMappingDeclaration"}
    assert descriptor.effective_policies["middleware_policy_declaration_incomplete"] is True
    proof = _proof(descriptor)
    assert proof["comparable_assembly"]["omitted_fields"] == ["middleware_policy_declaration"]
    result = compare_assembly_evidence(proof, proof)
    assert result.status == "incomparable" and result.reasons == ("incomplete_assembly_evidence",)
    assert compare_assembly_evidence(_proof(_build()), proof).changed_components == ("policy",)


@pytest.mark.parametrize("policy", [{"error": "retry", "attempts": 3}, {"error": ""}, {"error": 1}, {"error": None}])
def test_manual_policy_requires_exact_failure_marker(policy):
    proof = _proof(middlewares=(MiddlewareDescriptor("M", "host", policy),))
    assert proof["comparable_assembly"]["omitted_fields"] == []
    assert compare_assembly_evidence(proof, proof).status == "equivalent"


@pytest.mark.parametrize("schema", [{}, {"type": "object"}])
def test_tool_schema_fallback_is_complete(schema):
    from deerflow_extension_api import canonical_hash

    fail = Mock(side_effect=RuntimeError)
    tool = SimpleNamespace(get_input_schema=fail, args_schema=SimpleNamespace(model_json_schema=lambda: schema))
    descriptor = _build(tools=[tool])
    fail.assert_called_once_with()
    assert descriptor.tools[0].schema_hash == canonical_hash(schema)
    proof = _proof(descriptor)
    assert proof["comparable_assembly"]["omitted_fields"] == []
    assert compare_assembly_evidence(proof, proof).status == "equivalent"


@pytest.mark.parametrize(
    ("component", "changes"),
    [
        ("model", {"effective_model": "another"}),
        ("model", {"model_parameters": {"temperature": 0.5}}),
        ("model", {"thinking_enabled": True}),
        ("model", {"reasoning_effort": "high"}),
        ("instructions", {"base_prompt_hash": "different"}),
        ("instructions", {"effective_policies": {**POLICIES, "prompt_template_id": "different"}}),
        ("tools", {"tools": (replace(TOOLS[0], schema_hash="new"), TOOLS[1])}),
        ("tools", {"deferred_tool_names": ("read",)}),
        ("skills", {"enabled_skills": ("review",)}),
        ("skills", {"effective_policies": {**POLICIES, "skill_catalog_hash": "new"}}),
        ("policy", {"middlewares": STACK[::-1]}),
        ("policy", {"middlewares": (replace(STACK[0], policy_parameters={"limit": 8}), STACK[1])}),
        ("policy", {"namespace": "private"}),
        ("policy", {"agent_name": "writer"}),
        ("policy", {"effective_policies": {**POLICIES, "limit": 6}}),
    ],
)
def test_isolated_drift(component, changes):
    left, right = _proof(), _proof(**changes)
    assert left["comparable_assembly"]["overall_id"] != right["comparable_assembly"]["overall_id"]
    result = compare_assembly_evidence(left, right)
    assert result.status == "different" and result.reasons == ("component_mismatch",)
    assert result.changed_components == (component,)
    assert result.unchanged_components == tuple(name for name in COMPONENTS if name != component)


def test_rotation_preserves_history_and_rejects_different_key_ids(monkeypatch):
    def current():
        return project_assembly_evidence(DESCRIPTOR, thread_id="thread", run_id="run")

    monkeypatch.setenv(KEY, SECRET)
    monkeypatch.setenv(ID, KEY_ID)
    before = current()
    saved = deepcopy(before)
    monkeypatch.setenv(ID, "next")
    result = compare_assembly_evidence(before, current())
    assert result.status == "incomparable" and result.reasons == ("key_id_mismatch",)
    assert (result.left_key_id, result.right_key_id) == (KEY_ID, "next")
    assert result.changed_components == result.unchanged_components == ()
    monkeypatch.setenv(ID, KEY_ID)
    monkeypatch.setenv(KEY, KEY_BYTES[::-1].hex())
    result = compare_assembly_evidence(before, current())
    assert result.status == "different" and result.changed_components == COMPONENTS
    assert saved == before
    monkeypatch.delenv(KEY)
    with pytest.raises(AssemblyComparisonKeyError):
        current()
    monkeypatch.delenv(ID)
    assert "comparable_assembly" not in current()


@pytest.mark.parametrize("value", [SECRET, "hex:" + SECRET, "base64:" + base64.b64encode(KEY_BYTES).decode(), "b64:" + base64.b64encode(KEY_BYTES).decode().rstrip("=")])
def test_key_encodings(value):
    config = _config(value)
    assert config.source == "env"
    assert config.digest("test", b"x") == hmac.new(KEY_BYTES, b"deerflow-assembly-comparison-v1\x00test\x00x", hashlib.sha256).hexdigest()


def test_unprefixed_standard_and_urlsafe_base64_and_utf8():
    token = secrets.token_urlsafe(32)
    assert len(token) == 43
    assert _config(token) == _config("base64:" + token + "=") == _config(base64.urlsafe_b64decode(token + "=").hex())
    padded = base64.b64encode(bytes(range(224, 256))).decode()
    assert len(padded) == 44 and _config(padded) == _config("b64:" + padded.rstrip("=")) == _config(bytes(range(224, 256)).hex())
    text = "MiXeD-case/unique.test_0123456789~汉字"
    assert _config(text) == _config("raw:" + text) == _config(text.encode().hex())


def test_config_is_immutable():
    with pytest.raises(FrozenInstanceError):
        _config().key_id = "changed"


def test_invalid_settings_and_digest_inputs_have_fixed_diagnostics():
    with pytest.raises(AssemblyComparisonKeyError) as exc:
        load_comparable_assembly_key_config({KEY: SECRET.encode(), ID: KEY_ID})
    assert SECRET not in repr(exc.value)
    with pytest.raises(TypeError) as exc:
        _config().digest(SECRET + "\ud800", SECRET.encode())
    assert SECRET not in repr(exc.value)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "  ",
        "short",
        SECRET[:32],
        SECRET[:62],
        "a" * 64,
        "abcd" * 16,
        "raw:" + "abcdefgh" * 5,
        "raw:" + "a" * 80 + "bcdefghijklmnop",
        "raw:" + "abcde" * 7 + "fghi",
        "hex:123",
        "hex:" + SECRET + "!?",
        "hex:" + SECRET + " 00",
        "base64:!",
        "b64:a",
        "base64:" + "Z" * 44 + "==",
        "b64:" + base64.b64encode(KEY_BYTES).decode() + "!",
    ],
)
def test_reject_invalid_or_weak_keys(bad):
    with pytest.raises(AssemblyComparisonKeyError):
        _config(bad)


@pytest.mark.parametrize(
    "settings",
    [
        {KEY: SECRET},
        {FILE: "only-file"},
        {ID: KEY_ID},
        {KEY: SECRET, FILE: "file", ID: KEY_ID},
        {KEY: "", ID: KEY_ID},
        {FILE: " ", ID: KEY_ID},
        {KEY: SECRET, ID: "\t"},
        {FILE: "", KEY: SECRET, ID: KEY_ID},
    ],
)
def test_invalid_source_never_opts_out(settings):
    with pytest.raises(AssemblyComparisonKeyError):
        load_comparable_assembly_key_config(settings)


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "a b",
        "a\nb",
        "字",
        "x" * 129,
        "-label",
        SECRET,
        "label-" + SECRET,
        SECRET[2:18],
        SECRET.upper(),
        "prod-" + SECRET.upper(),
        "prod-" + SECRET[22:38].upper() + "-v1",
    ],
)
def test_reject_invalid_or_secret_bearing_id(bad_id):
    with pytest.raises(AssemblyComparisonKeyError) as exc:
        _config(key_id=bad_id)
    assert SECRET not in str(exc.value)


def test_decoded_key_cannot_be_public_id():
    text = "abcdefghijklmnopqrstuvwxyz0123456789"
    with pytest.raises(AssemblyComparisonKeyError):
        _config(text.encode().hex(), text)
    for key in ("raw:" + text, text.encode().hex()):
        with pytest.raises(AssemblyComparisonKeyError):
            _config(key, "prod-" + text[3:19].upper() + "-v1")
    with pytest.raises(AssemblyComparisonKeyError):
        _config("hex:" + SECRET, "label-" + SECRET)
    assert _config(key_id="  A" + "b" * 127 + "  ").key_id == "A" + "b" * 127


@pytest.mark.parametrize("kind", ["missing", "directory", "empty", "blank", "oversized", "binary"])
def test_bad_key_files(tmp_path, kind):
    if kind == "directory":
        path = tmp_path
    elif kind == "missing":
        path = tmp_path / "missing"
    else:
        data = {"empty": b"", "blank": b"\r\n", "oversized": SECRET.encode().ljust(4097), "binary": b"\xff\xfe" + SECRET.encode()}
        path = _key_file(tmp_path, data[kind])
    with pytest.raises(AssemblyComparisonKeyError):
        load_comparable_assembly_key_config({FILE: str(path), ID: KEY_ID})


def test_mounted_key_symlink_and_byte_limit(tmp_path):
    path = _key_file(tmp_path, ("\ufeff" + SECRET + "\r\n").encode().ljust(4096))
    link = tmp_path / "mounted"
    symlink_or_skip(link, path)
    config = load_comparable_assembly_key_config({FILE: str(link), ID: KEY_ID})
    assert config.source == "file" and config.digest("model", b"test") == _config().digest("model", b"test")


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="requires non-root POSIX file permissions")
def test_posix_permissions_and_special_files(tmp_path):
    path = _key_file(tmp_path)
    for mode in (0o400, 0o600, 0o440, 0o640):
        path.chmod(mode)
        assert load_comparable_assembly_key_config({FILE: str(path), ID: KEY_ID}).source == "file"
    for mode in (0o644, 0o666, 0o777, 0o000):
        path.chmod(mode)
        with pytest.raises(AssemblyComparisonKeyError):
            load_comparable_assembly_key_config({FILE: str(path), ID: KEY_ID})
    pipe = tmp_path / "named-pipe"
    os.mkfifo(pipe)
    with pytest.raises(AssemblyComparisonKeyError):
        load_comparable_assembly_key_config({FILE: str(pipe), ID: KEY_ID})


def test_concurrent_cache_reload_and_fresh_file_load(tmp_path, monkeypatch):
    path = _key_file(tmp_path, ("\ufeff" + SECRET + "\r\n").encode())
    monkeypatch.setenv(FILE, str(path))
    monkeypatch.setenv(ID, KEY_ID)
    with ThreadPoolExecutor(max_workers=8) as pool:
        configs = list(pool.map(lambda _: get_comparable_assembly_key_config(), range(32)))
    assert all(config is configs[0] for config in configs)
    assert configs[0].digest("model", b"test") == _config().digest("model", b"test")
    path.write_bytes(b"bad")
    assert get_comparable_assembly_key_config() is configs[0]
    with pytest.raises(AssemblyComparisonKeyError):
        load_comparable_assembly_key_config()
    reset_comparable_assembly_key_config()
    with pytest.raises(AssemblyComparisonKeyError):
        get_comparable_assembly_key_config()


def test_sensitive_values_never_leave_the_projection(tmp_path, caplog):
    api, bearer, url, middleware, prompt, policy, key = (secrets.token_hex(24) for _ in range(7))
    config = _config("raw:" + key)
    descriptor = replace(
        DESCRIPTOR,
        model_parameters={"api_key": api, "headers": {"Authorization": "Bearer " + bearer}, "url": "https://example.test/" + url, "seed": api},
        middlewares=(MiddlewareDescriptor("test", "host", {"token": middleware}),),
        base_prompt_hash=prompt,
        effective_policies={**POLICIES, "config": policy},
    )
    proof = project_assembly_evidence(descriptor, thread_id="thread", run_id="run", key_config=config)
    result = compare_assembly_evidence(proof, proof)
    outputs = [json.dumps(proof), repr(config), str(config), repr(result), str(result), json.dumps(result.to_dict())]
    path = _key_file(tmp_path, ("hex:" + key + "!!").encode())
    for settings in ({KEY: "hex:" + key + "!!", ID: KEY_ID}, {KEY: key, ID: key}, {FILE: str(path), ID: KEY_ID}):
        with pytest.raises(AssemblyComparisonKeyError) as exc:
            load_comparable_assembly_key_config(settings)
        outputs.append(repr(exc.value))
    outputs.append(caplog.text)
    for sentinel in (api, bearer, url, middleware, prompt, policy, key):
        assert all(sentinel not in output for output in outputs)


def test_key_errors_discard_sensitive_exception_context(tmp_path):
    path = _key_file(tmp_path, SECRET.encode() + b"\xff")
    for settings in ({FILE: str(path), ID: KEY_ID}, {FILE: str(tmp_path / SECRET), ID: KEY_ID}, {KEY: SECRET + "\ud800", ID: KEY_ID}):
        with pytest.raises(AssemblyComparisonKeyError) as exc:
            load_comparable_assembly_key_config(settings)
        assert exc.value.__context__ is None
        assert SECRET not in repr(exc.value)


def test_projection_errors_discard_provider_details(caplog):
    descriptor = replace(DESCRIPTOR, model_parameters={"provider": SECRET + "\ud800"})
    with pytest.raises(ValueError) as exc:
        project_assembly_evidence(descriptor, thread_id="thread", run_id="run", key_config=_config())
    assert exc.value.__context__ is None
    assert SECRET not in repr(exc.value) + str(exc.value) + caplog.text


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        ("skill_catalog_hash", {"effective_policies": {}}),
        ("skill_content", {"effective_policies": {**POLICIES, "skill_content_incomplete": True}}),
        ("middleware_policy_declaration", {"effective_policies": {**POLICIES, "middleware_policy_declaration_incomplete": True}}),
        ("effective_model", {"effective_model": " "}),
        ("effective_model", {"effective_model": None}),
        ("base_prompt_hash", {"base_prompt_hash": ""}),
        ("base_prompt_hash", {"base_prompt_hash": 1}),
        ("middleware_policy_declaration", {"middlewares": (MiddlewareDescriptor("failed", "host", {"error": "ValueError"}),)}),
    ],
)
def test_incomplete_even_against_itself(name, changes):
    proof = _proof(**changes)
    assert proof["comparable_assembly"]["omitted_fields"] == [name]
    result = compare_assembly_evidence(proof, proof)
    assert result.status == "incomparable" and result.reasons == ("incomplete_assembly_evidence",)
    assert result.unchanged_components == COMPONENTS
    result = compare_assembly_evidence(_proof(), proof)
    assert result.status == "incomparable" and result.reasons == ("omitted_fields_mismatch", "incomplete_assembly_evidence")
    assert result.changed_components and result.unchanged_components


def test_multiple_omissions_sorted_and_empty_skill_set_needs_no_catalog():
    proof = _proof(effective_model="", base_prompt_hash="", effective_policies={})
    assert proof["comparable_assembly"]["omitted_fields"] == ["base_prompt_hash", "effective_model", "skill_catalog_hash"]
    assert _proof(enabled_skills=(), effective_policies={})["comparable_assembly"]["omitted_fields"] == []


def test_omitted_fields_compare_as_a_set():
    left = _proof(effective_model="", base_prompt_hash="")
    right = deepcopy(left)
    right["comparable_assembly"]["omitted_fields"].reverse()
    result = compare_assembly_evidence(left, right)
    assert result.status == "incomparable" and result.reasons == ("incomplete_assembly_evidence",)
    assert result.unchanged_components == COMPONENTS
    right["comparable_assembly"]["omitted_fields"].append("effective_model")
    assert compare_assembly_evidence(left, right) == result


def test_malformed_model_cannot_publish_provider_settings():
    proof = _proof(effective_model={"api_key": "private-provider-value"})
    assert proof["model"] is None and "private-provider-value" not in json.dumps(proof)
    assert proof["comparable_assembly"]["omitted_fields"] == ["effective_model"]
    assert compare_assembly_evidence(proof, proof).status == "incomparable"
    descriptor = replace(DESCRIPTOR, effective_model={"api_key": SECRET}, agent_name={"token": SECRET})
    for config in (None, _config()):
        proof = project_assembly_evidence(descriptor, thread_id="thread", run_id="run", key_config=config)
        assert proof["model"] is proof["agent"] is None
        assert SECRET not in json.dumps(proof)


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (None, "invalid_evidence_shape"),
        ([], "invalid_evidence_shape"),
        ("proof", "invalid_evidence_shape"),
        ({}, "missing_comparable_evidence"),
        ({"comparable_assembly": []}, "invalid_comparable_evidence"),
        ({"comparable_assembly": None}, "invalid_comparable_evidence"),
        ({"comparable_assembly": {}}, "invalid_comparable_evidence"),
    ],
)
def test_invalid_shapes(bad, reason):
    for result in (compare_assembly_evidence(bad, _proof()), compare_assembly_evidence(_proof(), bad)):
        assert result.status == "incomparable" and result.reasons == (reason,)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("schema_version", 2, "schema_version_mismatch"),
        ("algorithm", "other", "algorithm_mismatch"),
        ("schema_version", True, "invalid_comparable_evidence"),
        ("algorithm", [], "invalid_comparable_evidence"),
        ("components", {}, "missing_component"),
        ("components", [], "invalid_comparable_evidence"),
        ("overall_id", "z" * 64, "invalid_comparable_evidence"),
        ("omitted_fields", "none", "invalid_comparable_evidence"),
        ("omitted_fields", [{}], "invalid_comparable_evidence"),
        ("omitted_fields", [""], "invalid_comparable_evidence"),
        ("key_id", "bad id", "invalid_comparable_evidence"),
    ],
)
def test_invalid_comparable_block(field, value, reason):
    proof = _proof()
    proof["comparable_assembly"][field] = value
    result = compare_assembly_evidence(_proof(), proof)
    assert result.status == "incomparable" and result.reasons == (reason,)
    if field in ("overall_id", "omitted_fields"):
        assert result.unchanged_components == COMPONENTS
    if reason.endswith("_mismatch"):
        result = compare_assembly_evidence(proof, proof)
        assert result.status == "incomparable" and result.reasons == ("unsupported_" + field,)
        assert result.changed_components == result.unchanged_components == ()


@pytest.mark.parametrize(
    ("field", "value", "components"),
    [
        ("schema_version", 2, {**dict.fromkeys(COMPONENTS, "0" * 64), "extra": "1" * 64}),
        ("schema_version", 2, {"renamed": "future-format"}),
        ("algorithm", "future", dict.fromkeys(COMPONENTS, "short")),
    ],
)
def test_unsupported_format_skips_v1_component_validation(field, value, components):
    proof = _proof()
    proof["comparable_assembly"].update({field: value, "components": components, "overall_id": "future-format"})
    result = compare_assembly_evidence(proof, deepcopy(proof))
    assert result.status == "incomparable" and result.reasons == ("unsupported_" + field,)
    assert result.changed_components == result.unchanged_components == ()


def test_bad_component_and_tampered_overall():
    proof = _proof()
    block = proof["comparable_assembly"]
    block["overall_id"] = "0" * 64
    result = compare_assembly_evidence(proof, _proof())
    assert result.status == "different" and result.reasons == ("overall_id_mismatch",)
    assert result.unchanged_components == COMPONENTS
    for invalid in (None, [], "z" * 64, "a" * 63, "字" * 64):
        block["components"]["model"] = invalid
        result = compare_assembly_evidence(proof, _proof())
        assert result.status == "incomparable" and result.reasons == ("invalid_comparable_evidence",)
    del block["components"]["model"]
    assert compare_assembly_evidence(proof, _proof()).reasons == ("missing_component",)


@pytest.mark.parametrize("field", ["agent_name", "effective_model"])
def test_total_evidence_budget_includes_comparison(field):
    with pytest.raises(ValueError, match="^Assembly evidence limit$"):
        _proof(**{field: "x" * 8001})
    descriptor = replace(DESCRIPTOR, **{field: "x" * 6800})
    assert project_assembly_evidence(descriptor, thread_id="t", run_id="r", key_config=None)
    with pytest.raises(ValueError, match="^Assembly evidence limit$"):
        project_assembly_evidence(descriptor, thread_id="t", run_id="r", key_config=_config())


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("field", ["model_parameters", "effective_policies"])
def test_nonfinite_numbers_fail_before_fingerprint(field, value):
    descriptor = replace(DESCRIPTOR, **{field: {"nested": [value]}})
    with pytest.raises(ValueError):
        project_assembly_evidence(descriptor, thread_id="t", run_id="r", key_config=_config())
    assert "fingerprint" not in vars(descriptor)


@pytest.mark.asyncio
async def test_run_manager_persists_an_immutable_json_snapshot():
    store = MemoryRunStore()
    manager = RunManager(store=store)
    try:
        record = await manager.create("thread")
        proof = project_assembly_evidence(DESCRIPTOR, thread_id=record.thread_id, run_id=record.run_id, key_config=_config())
        await manager.record_assembly_evidence(record.run_id, proof)
        proof["comparable_assembly"]["components"].clear()
        row = await store.get(record.run_id)
        retained = json.loads(json.dumps(row["metadata"]))[EVIDENCE_KEY]
        assert retained["run_id"] == record.run_id and retained == record.metadata[EVIDENCE_KEY]
        assert compare_assembly_evidence(_proof(), retained).status == "equivalent"
    finally:
        await manager.shutdown()
