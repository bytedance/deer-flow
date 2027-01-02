"""Unit tests for sandbox.options, startup config validation, and normalization."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from uuid import UUID

import pytest
from pydantic import BaseModel, ConfigDict, Field, RootModel, SecretBytes, SecretStr, ValidationError, field_serializer, model_serializer

from deerflow.config.sandbox_config import SandboxConfig, SandboxNetworkConfig, SandboxOwnershipConfig
from deerflow.sandbox import (
    EffectiveSandboxBindingSpec,
    SandboxCapabilities,
    SandboxConfigValidationError,
    SandboxProviderDescriptor,
    get_builtin_sandbox_descriptors,
    resolve_and_validate_sandbox_config,
    resolve_sandbox_descriptor,
)


class _SecretUnserializable:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    def __repr__(self) -> str:
        return f"_SecretUnserializable({self.secret!r})"

    def __str__(self) -> str:
        return f"SECRET_STR:{self.secret}"


def _make_mapped_descriptor(
    *,
    legacy_option_mappings: dict[str, str] | None = None,
    accepted_option_keys: frozenset[str] | None = frozenset(),
    accepted_legacy_extra_keys: frozenset[str] = frozenset(),
    validate_config: object = None,
) -> SandboxProviderDescriptor:
    return SandboxProviderDescriptor(
        id="acme",
        display_name="Acme",
        factory="acme.sandbox:AcmeSandboxProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(
            supports_isolated_bash=True,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        ),
        validate_config=validate_config,  # type: ignore[arg-type]
        accepted_legacy_extra_keys=accepted_legacy_extra_keys,
        legacy_option_mappings=MappingProxyType(legacy_option_mappings or {}),
        accepted_option_keys=accepted_option_keys,
    )


# ---------------------------------------------------------------------------
# 1. SandboxConfig.options, hide_input_in_errors & reload_boundary
# ---------------------------------------------------------------------------


def test_sandbox_config_options_defaults_and_none_normalization():
    assert SandboxConfig(use="local").options == {}

    none_cfg = SandboxConfig.model_validate({"use": "local", "options": None})
    assert none_cfg.options == {}
    assert "options" in none_cfg.model_fields_set

    mapping_cfg = SandboxConfig.model_validate({"use": "acme.mod:Provider", "options": {"region": "us-east-1"}})
    assert mapping_cfg.options == {"region": "us-east-1"}


@pytest.mark.parametrize("bad_options", ["sk-secret-raw-string", ["sk-secret-list-item"], 12345, True])
def test_sandbox_config_options_rejects_non_mapping_without_leaking_value(bad_options):
    with pytest.raises(ValidationError) as exc_info:
        SandboxConfig.model_validate({"use": "local", "options": bad_options})

    rendered = str(exc_info.value)
    assert "sandbox.options" in rendered
    assert "input_value" not in rendered
    assert "sk-secret-raw-string" not in rendered
    assert "sk-secret-list-item" not in rendered
    assert "12345" not in rendered


@pytest.mark.parametrize("bad_key", ["", "   ", " token ", "token\n", "\ud800", 123, None])
def test_sandbox_config_options_rejects_invalid_keys_without_leaking_values(bad_key):
    secret = "super-secret-token-999"
    with pytest.raises(ValidationError) as exc_info:
        SandboxConfig.model_validate({"use": "local", "options": {bad_key: secret}})

    rendered = str(exc_info.value)
    assert "sandbox.options" in rendered
    assert "input_value" not in rendered
    assert secret not in rendered


def test_sandbox_config_and_submodels_hide_input_in_errors_masks_secret_inputs():
    secret = "sk-live-do-not-leak-input-value"
    with pytest.raises(ValidationError) as exc_info:
        SandboxConfig.model_validate({"use": "aio", "port": secret})
    assert secret not in str(exc_info.value)
    assert "input_value" not in str(exc_info.value)

    redis_secret = "redis://:super-secret-redis-pass@redis.internal:6379/1"
    with pytest.raises(ValidationError) as ownership_exc:
        SandboxOwnershipConfig.model_validate({"type": "redis", "redis_mode": "cluster", "redis_url": redis_secret})
    assert "super-secret-redis-pass" not in str(ownership_exc.value)
    assert "input_value" not in str(ownership_exc.value)

    domain_secret = "https://user:secret-domain-pass@bad.internal"
    with pytest.raises(ValidationError) as network_exc:
        SandboxNetworkConfig.model_validate({"allow_domains": [domain_secret]})
    assert "invalid sandbox network allowlist domain at index 0" in str(network_exc.value)
    assert "secret-domain-pass" not in str(network_exc.value)
    assert "input_value" not in str(network_exc.value)


@pytest.mark.parametrize(
    "bad_domain",
    ["https://secret.example", "127.0.0.1", "bad..example.com", "a" * 64 + ".example.com"],
)
def test_sandbox_network_allow_domains_reports_index_without_echoing_value(bad_domain):
    with pytest.raises(ValidationError) as exc_info:
        SandboxNetworkConfig.model_validate({"allow_domains": ["pypi.org", bad_domain]})
    rendered = str(exc_info.value)
    assert "invalid sandbox network allowlist domain at index 1" in rendered
    assert bad_domain not in rendered
    assert "input_value" not in rendered


# ---------------------------------------------------------------------------
# 2. Four-case legacy-vs-sandbox.options conflict matrix
# ---------------------------------------------------------------------------


def test_conflict_matrix_case1_legacy_only_migrates_with_secret_safe_warning(caplog):
    secret = "sk-legacy-only-secret-val"
    descriptor = _make_mapped_descriptor(legacy_option_mappings={"api_key": "token", "image": "container_image"})
    cfg = SandboxConfig(use="acme", api_key=secret, image="acme/img:1")

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        spec = resolve_and_validate_sandbox_config(cfg, descriptor=descriptor)

    assert spec.effective_options["token"] == secret
    assert spec.effective_options["container_image"] == "acme/img:1"
    messages = "\n".join(record.getMessage() for record in caplog.records)
    for path in ("sandbox.api_key", "sandbox.options.token", "sandbox.image", "sandbox.options.container_image"):
        assert path in messages
    assert secret not in messages
    assert "acme/img:1" not in messages


def test_conflict_matrix_case2_options_only_and_options_none_avoid_false_conflicts(caplog):
    descriptor = _make_mapped_descriptor(
        legacy_option_mappings={
            "auto_restart": "restart_on_crash",  # declared default True
            "bash_command_timeout": "command_timeout",  # declared default 600
            "api_key": "token",  # legacy extra
        }
    )
    cfg = SandboxConfig(use="acme", options={"restart_on_crash": False, "command_timeout": 120.0, "token": "sk-opt"})
    cfg_none = SandboxConfig.model_validate({"use": "acme", "options": None})
    assert "options" in cfg_none.model_fields_set

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        spec = resolve_and_validate_sandbox_config(cfg, descriptor=descriptor)
        spec_none = resolve_and_validate_sandbox_config(cfg_none, descriptor=descriptor)

    assert not caplog.records
    assert spec.effective_options == {"restart_on_crash": False, "command_timeout": 120.0, "token": "sk-opt"}
    assert dict(spec_none.effective_options) == {}


def test_conflict_matrix_case3_equal_canonical_json_and_integral_float_coercion(caplog):
    secret = "sk-matching-secret-val"
    descriptor = _make_mapped_descriptor(legacy_option_mappings={"api_key": "token", "nested_cfg": "nested", "bash_command_timeout": "command_timeout"})
    cfg = SandboxConfig(
        use="acme",
        api_key=secret,
        nested_cfg={"b": 2, "a": secret},
        bash_command_timeout=120,  # Pydantic coerces int -> 120.0
        options={"token": secret, "nested": {"a": secret, "b": 2}, "command_timeout": 120},
    )

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        spec_both = resolve_and_validate_sandbox_config(cfg, descriptor=descriptor)
        spec_opt_only = resolve_and_validate_sandbox_config(
            SandboxConfig(use="acme", options={"token": secret, "nested": {"a": secret, "b": 2}, "command_timeout": 120}),
            descriptor=descriptor,
        )

    assert len(caplog.records) == 3
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "sandbox.api_key" in messages and "sandbox.options.token" in messages
    assert "sandbox.nested_cfg" in messages and "sandbox.options.nested" in messages
    assert secret not in messages
    assert spec_both.config_fingerprint == spec_opt_only.config_fingerprint

    # -0.0 and 0.0 normalize identically as floats while staying distinct from False and int 0.
    spec_zero_f = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"command_timeout": 0.0}), descriptor=descriptor)
    spec_neg_zero = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"command_timeout": -0.0}), descriptor=descriptor)
    spec_zero_i = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"command_timeout": 0}), descriptor=descriptor)
    spec_false = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"command_timeout": False}), descriptor=descriptor)
    assert spec_zero_f.config_fingerprint == spec_neg_zero.config_fingerprint
    assert spec_zero_f.config_fingerprint != spec_false.config_fingerprint
    assert spec_zero_f.config_fingerprint != spec_zero_i.config_fingerprint

    # Untyped extras and options preserve int vs float distinction when providers distinguish them.
    spec_boxd_int = resolve_and_validate_sandbox_config(SandboxConfig(use="boxd", vcpu=2))
    spec_boxd_float = resolve_and_validate_sandbox_config(SandboxConfig(use="boxd", vcpu=2.0))
    assert spec_boxd_int != spec_boxd_float
    assert spec_boxd_int.config_fingerprint != spec_boxd_float.config_fingerprint

    spec_vefaas_int = resolve_and_validate_sandbox_config(SandboxConfig(use="vefaas", function_id=2))
    spec_vefaas_float = resolve_and_validate_sandbox_config(SandboxConfig(use="vefaas", function_id=2.0))
    assert spec_vefaas_int != spec_vefaas_float
    assert spec_vefaas_int.config_fingerprint != spec_vefaas_float.config_fingerprint

    spec_opt_int = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"count": 2}))
    spec_opt_float = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"count": 2.0}))
    assert spec_opt_int != spec_opt_float
    assert spec_opt_int.config_fingerprint != spec_opt_float.config_fingerprint

    # Declared float fields (e.g. bash_command_timeout) still coerce int and float identically.
    spec_timeout_int = resolve_and_validate_sandbox_config({"use": "aio", "bash_command_timeout": 120})
    spec_timeout_float = resolve_and_validate_sandbox_config({"use": "aio", "bash_command_timeout": 120.0})
    assert spec_timeout_int == spec_timeout_float


def test_conflict_matrix_declared_field_normalizers_preserve_case3_and_fingerprint_parity(caplog):
    descriptor = _make_mapped_descriptor(legacy_option_mappings={"mounts": "mounts", "network": "net"})
    same_mounts = [{"host_path": "/h", "container_path": "/mnt/x/"}]
    raw_net = {"allow_domains": ["EXAMPLE.COM."]}

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        spec_both = resolve_and_validate_sandbox_config(
            SandboxConfig(use="acme", mounts=same_mounts, network=raw_net, options={"mounts": same_mounts, "net": raw_net}),
            descriptor=descriptor,
        )
        spec_legacy = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", mounts=same_mounts, network=raw_net), descriptor=descriptor)
        spec_opt = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"mounts": same_mounts, "net": raw_net}), descriptor=descriptor)

    assert spec_both == spec_legacy == spec_opt
    assert spec_opt.effective_options["mounts"][0]["container_path"] == "/mnt/x"
    assert spec_opt.effective_options["net"]["allow_domains"] == ("example.com",)

    # Mapping / SimpleNamespace doubles also go through declared-field normalization cleanly.
    ns_both = SimpleNamespace(
        use="acme",
        mounts=same_mounts,
        network=raw_net,
        options={"mounts": [{"host_path": "/h", "container_path": "/mnt/x"}], "net": {"allow_domains": ["example.com"]}},
    )
    dict_both = {
        "use": "acme",
        "mounts": same_mounts,
        "network": raw_net,
        "options": {"mounts": same_mounts, "net": raw_net},
    }
    assert resolve_and_validate_sandbox_config(ns_both, descriptor=descriptor).config_fingerprint == spec_opt.config_fingerprint
    assert resolve_and_validate_sandbox_config(dict_both, descriptor=descriptor).config_fingerprint == spec_opt.config_fingerprint

    # Fallback branch: when option value fails declared-field validation (e.g. non-int port),
    # normalization falls back to raw value rather than crashing.
    port_desc = _make_mapped_descriptor(legacy_option_mappings={"port": "port"})
    spec_fallback = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"port": "not-a-port"}), descriptor=port_desc)
    assert spec_fallback.effective_options["port"] == "not-a-port"
    with pytest.raises(SandboxConfigValidationError, match="sandbox.port"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme", port=8080, options={"port": "not-a-port"}), descriptor=port_desc)


@pytest.mark.parametrize(
    ("legacy_val", "option_val"),
    [("sk-legacy-secret-A", "sk-option-secret-B"), (1, True)],
)
def test_conflict_matrix_case4_differing_values_raises_secret_safe_error(legacy_val, option_val):
    descriptor = _make_mapped_descriptor(legacy_option_mappings={"api_key": "token", "auto_restart": "restart_on_crash"})
    cfg = SandboxConfig(use="acme", api_key=legacy_val, options={"token": option_val})

    with pytest.raises(SandboxConfigValidationError) as exc_info:
        resolve_and_validate_sandbox_config(cfg, descriptor=descriptor)
    message = str(exc_info.value)
    assert "sandbox.api_key" in message and "sandbox.options.token" in message
    assert str(legacy_val) not in message and str(option_val) not in message
    assert exc_info.value.__context__ is None

    # Explicitly passing the declared default still conflicts with a differing option.
    with pytest.raises(SandboxConfigValidationError) as exc_default:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme", auto_restart=True, options={"restart_on_crash": False}), descriptor=descriptor)
    assert "sandbox.auto_restart" in str(exc_default.value)
    assert "sandbox.options.restart_on_crash" in str(exc_default.value)


@pytest.mark.parametrize(
    "mapping_order",
    [
        {"old_token": "token", "image": "token"},
        {"image": "token", "old_token": "token"},
    ],
)
def test_conflict_matrix_multi_legacy_keys_and_no_premature_warnings(caplog, mapping_order):
    descriptor = _make_mapped_descriptor(legacy_option_mappings=mapping_order)
    with pytest.raises(SandboxConfigValidationError) as exc_info:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme", old_token="sk-first", image="sk-second"), descriptor=descriptor)
    msg = str(exc_info.value)
    assert "sandbox.old_token" in msg and "sandbox.image" in msg and "sandbox.options.token" in msg
    assert "sk-first" not in msg and "sk-second" not in msg

    spec_legacy = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", old_token="sk-same"), descriptor=descriptor)
    spec_opt = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"token": "sk-same"}), descriptor=descriptor)
    spec_both_legacy = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", old_token="sk-same", image="sk-same"), descriptor=descriptor)
    assert spec_legacy.config_fingerprint == spec_opt.config_fingerprint == spec_both_legacy.config_fingerprint

    # 3-way disagreement: legacy_a == options.token, but legacy_b differs.
    with pytest.raises(SandboxConfigValidationError) as exc_three_way:
        resolve_and_validate_sandbox_config(
            SandboxConfig(use="acme", old_token="sk-same", image="sk-different", options={"token": "sk-same"}),
            descriptor=descriptor,
        )
    three_way_msg = str(exc_three_way.value)
    assert "sandbox.image" in three_way_msg and "sandbox.options.token" in three_way_msg
    assert "sk-same" not in three_way_msg and "sk-different" not in three_way_msg

    # Failed validation on an unknown option must emit zero premature warnings.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        with pytest.raises(SandboxConfigValidationError, match="sandbox.options.typo"):
            resolve_and_validate_sandbox_config(SandboxConfig(use="acme", old_token="sk-1", options={"typo": "v"}), descriptor=descriptor)
    assert not caplog.records

    # Destination normalization must be independent of legacy_option_mappings insertion order.
    desc_extra_first = _make_mapped_descriptor(legacy_option_mappings={"old_port": "port", "port": "port"})
    desc_declared_first = _make_mapped_descriptor(legacy_option_mappings={"port": "port", "old_port": "port"})
    spec_opt_a = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"port": "8080"}), descriptor=desc_extra_first)
    spec_opt_b = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"port": "8080"}), descriptor=desc_declared_first)
    spec_old_port = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", old_port="8080"), descriptor=desc_extra_first)
    spec_decl_port = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", port=8080), descriptor=desc_extra_first)
    assert spec_opt_a.effective_options["port"] == 8080 and type(spec_opt_a.effective_options["port"]) is int
    assert spec_opt_b.effective_options["port"] == 8080 and type(spec_opt_b.effective_options["port"]) is int
    assert spec_opt_a.config_fingerprint == spec_opt_b.config_fingerprint == spec_old_port.config_fingerprint == spec_decl_port.config_fingerprint


# ---------------------------------------------------------------------------
# 3. Unknown-key policy & legacy extra key coverage / drift guards
# ---------------------------------------------------------------------------


def test_unknown_option_error_unknown_extra_warning_and_custom_option_policies(caplog):
    secret = "sk-unknown-key-secret"
    with pytest.raises(SandboxConfigValidationError) as exc_opt:
        resolve_and_validate_sandbox_config(SandboxConfig(use="local", options={"typo_key": secret}))
    assert "sandbox.options.typo_key" in str(exc_opt.value)
    assert secret not in str(exc_opt.value)

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        spec = resolve_and_validate_sandbox_config(SandboxConfig(use="aio", unexpected_extra=secret))
    assert spec.provider_id == "aio"
    assert "sandbox.unexpected_extra" in "\n".join(r.getMessage() for r in caplog.records)
    assert secret not in "\n".join(r.getMessage() for r in caplog.records)

    # Strict accepted_option_keys vs unrestricted accepted_option_keys=None.
    strict_desc = _make_mapped_descriptor(accepted_option_keys=frozenset({"allowed"}))
    assert resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"allowed": 1}), descriptor=strict_desc).effective_options == {"allowed": 1}
    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.denied"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"denied": 1}), descriptor=strict_desc)

    open_desc = _make_mapped_descriptor(accepted_option_keys=None)
    assert resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"anything": "ok"}), descriptor=open_desc).effective_options == {"anything": "ok"}


def test_builtin_legacy_extra_keys_overlap_and_drift_guards():
    declared = set(SandboxConfig.model_fields)
    for descriptor in get_builtin_sandbox_descriptors():
        assert not (descriptor.accepted_legacy_extra_keys & declared)

    from deerflow.community.e2b_sandbox.e2b_sandbox_provider import E2B_EXTRA_CONFIG_KEYS
    from deerflow.community.vefaas_sandbox.provider import VEFAAS_EXTRA_CONFIG_KEYS

    assert resolve_sandbox_descriptor("e2b").accepted_legacy_extra_keys == E2B_EXTRA_CONFIG_KEYS  # type: ignore[union-attr]
    assert resolve_sandbox_descriptor("vefaas").accepted_legacy_extra_keys == VEFAAS_EXTRA_CONFIG_KEYS  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("provider_id", "valid_extras"),
    [
        (
            "opensandbox",
            {
                "api_key": "k",
                "domain": "sandbox.example.com",
                "protocol": "https",
                "request_timeout": 30,
                "use_server_proxy": False,
                "secure_access": True,
                "ready_timeout": 30,
                "sandbox_timeout": 14400,
                "resource": {"cpu": "2", "memory": "4Gi"},
                "resource_requests": {"cpu": "1", "memory": "2Gi"},
                "thread_workspace": {"size": "2Gi"},
            },
        ),
        (
            "boxd",
            {
                "boxd_api_key": "k",
                "org": "acme",
                "region": "us-west",
                "vcpu": 2,
                "memory": 4096,
                "from_snapshot": "snap-1",
                "auto_suspend_timeout": 300,
                "ready_timeout": 60,
                "labels": {"env": "test"},
                "name_prefix": "df",
            },
        ),
        (
            "tenki",
            {
                "api_key": "k",
                "base_url": "https://tenki.example.com",
                "home_dir": "/home/user",
                "workspace_id": "ws-1",
                "cpu_cores": 2,
                "memory_mb": 2048,
                "max_duration": 3600,
                "sticky": True,
                "project_id": "legacy-proj-1",
            },
        ),
        ("boxlite", {"memory_mib": 2048, "cpus": 2}),
    ],
)
def test_builtin_providers_emit_zero_warnings_for_valid_legacy_extra_keys(caplog, provider_id, valid_extras):
    descriptor = resolve_sandbox_descriptor(provider_id)
    assert descriptor is not None
    assert set(valid_extras) == descriptor.accepted_legacy_extra_keys

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        spec = resolve_and_validate_sandbox_config(SandboxConfig(use=provider_id, **valid_extras))
    assert spec.provider_id == provider_id
    assert not caplog.records


def test_boxd_warns_on_api_key_and_unregistered_custom_provider_passes_through(caplog):
    secret = "sk-wrong-boxd-key"
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="boxd", api_key=secret))
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "sandbox.api_key" in messages and secret not in messages

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        spec = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.external:CustomProvider", legacy_flag="on", options={"endpoint": "https://acme.internal", "retries": 3}))
    assert spec.provider_id is None
    assert spec.factory_path == "acme.external:CustomProvider"
    assert spec.effective_options == {"endpoint": "https://acme.internal", "retries": 3}
    # The only warning is PR 1.1's intentional catalog fail-closed transitional
    # notice; config validation itself must not warn on extra="allow" keys.
    assert not [r for r in caplog.records if r.name == "deerflow.sandbox.config_validation"]
    assert all(r.name == "deerflow.sandbox.catalog" for r in caplog.records)


# ---------------------------------------------------------------------------
# 4. AIO lazy validate_config hook, hook isolation & SDK-free guarantee
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "aio_use",
    [
        "aio",
        "deerflow.community.aio_sandbox:AioSandboxProvider",
        "deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider",
        "deerflow.community.aio_sandbox.__init__:AioSandboxProvider",
    ],
)
def test_aio_validate_config_rejects_invalid_provisioner_environment(aio_use):
    secret = "super-secret-env-value-with-\x00-nul"
    for cfg in (
        SandboxConfig(use=aio_use, provisioner_url="http://provisioner:8002", environment={"API_SECRET": secret}),
        {"use": aio_use, "provisioner_url": "http://provisioner:8002", "environment": {"API_SECRET": secret}},
    ):
        with pytest.raises(SandboxConfigValidationError) as exc_info:
            resolve_and_validate_sandbox_config(cfg)
        msg = str(exc_info.value)
        assert "sandbox.environment" in msg and "API_SECRET" in msg
        assert "super-secret-env-value" not in msg
        assert exc_info.value.__context__ is None


def test_aio_validate_config_edge_cases_and_valid_modes(monkeypatch):
    long_secret = "S" * 1025
    with pytest.raises(SandboxConfigValidationError) as exc_long:
        resolve_and_validate_sandbox_config(SandboxConfig(use="aio", provisioner_url="http://provisioner:8002", environment={"BIG": long_secret}))
    assert "BIG" in str(exc_long.value) and "1024" in str(exc_long.value) and long_secret not in str(exc_long.value)

    with pytest.raises(SandboxConfigValidationError, match="sandbox.environment key"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="aio", provisioner_url="http://provisioner:8002", environment={"BAD-KEY": "ok"}))
    with pytest.raises(SandboxConfigValidationError, match="at most 32"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="aio", provisioner_url="http://provisioner:8002", environment={f"V_{i}": "v" for i in range(33)}))

    from deerflow.community.aio_sandbox import aio_sandbox_provider as aio_mod
    from deerflow.community.aio_sandbox import local_backend as local_mod
    from deerflow.community.aio_sandbox import remote_backend as remote_mod
    from deerflow.community.aio_sandbox.remote_backend import validate_aio_sandbox_config

    for bad_env in ([], "", 0, False, "secret-env-str"):
        with pytest.raises(SandboxConfigValidationError, match="sandbox.environment") as exc_bad_env:
            resolve_and_validate_sandbox_config(SimpleNamespace(use="aio", provisioner_url="http://provisioner:8002", environment=bad_env))
        assert "secret-env-str" not in str(exc_bad_env.value)
        assert exc_bad_env.value.__context__ is None
        with pytest.raises(SandboxConfigValidationError, match="sandbox.environment must be a mapping"):
            validate_aio_sandbox_config({"provisioner_url": "http://provisioner:8002", "environment": bad_env}, {})

    with pytest.raises(SandboxConfigValidationError, match="sandbox.environment"):
        resolve_and_validate_sandbox_config(SimpleNamespace(use="aio", provisioner_url="http://provisioner:8002", environment={1: "v"}))
    with pytest.raises(SandboxConfigValidationError, match="sandbox.environment keys must be strings"):
        validate_aio_sandbox_config({"provisioner_url": "http://provisioner:8002", "environment": {1: "v"}}, {})
    with pytest.raises(SandboxConfigValidationError, match="sandbox.environment"):
        resolve_and_validate_sandbox_config(SimpleNamespace(use="aio", provisioner_url="http://provisioner:8002", environment={"PORT": 8080}))
    with pytest.raises(SandboxConfigValidationError, match="must be a string"):
        validate_aio_sandbox_config({"provisioner_url": "http://provisioner:8002", "environment": {"PORT": 8080}}, {})

    # Valid local (absent or empty provisioner_url) and remote (non-empty, including whitespace, matching AioSandboxProvider._create_backend).
    assert resolve_and_validate_sandbox_config(SandboxConfig(use="aio", environment={f"V_{i}": "v" for i in range(35)})).capabilities.lark_cli_runtime_mode == "local_mount"
    assert resolve_and_validate_sandbox_config(SandboxConfig(use="aio", provisioner_url="", environment={"BAD-KEY": "v"})).capabilities.lark_cli_runtime_mode == "local_mount"
    with pytest.raises(SandboxConfigValidationError, match="sandbox.environment key"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="aio", provisioner_url="   ", environment={"BAD-KEY": "v"}))
    assert resolve_and_validate_sandbox_config(SandboxConfig(use="aio", provisioner_url="   ", environment={})).capabilities.lark_cli_runtime_mode == "remote_probe"
    assert resolve_and_validate_sandbox_config(SandboxConfig(use="aio", provisioner_url="http://provisioner:8002", environment={})).capabilities.lark_cli_runtime_mode == "remote_probe"
    env_owned = {f"V_{i}": "v" for i in range(32)} | {"AIO_BASH_MAX_SESSIONS": "4", "DEERFLOW_LARK_BROKER_URL": "http://broker"}
    assert resolve_and_validate_sandbox_config(SandboxConfig(use="aio", provisioner_url="http://provisioner:8002", environment=env_owned)).capabilities.lark_cli_runtime_mode == "remote_probe"

    # Verify AioSandboxProvider._create_backend() agrees on mode selection for "" (local) vs "   " (remote).
    for url, expected_backend_cls in (("", local_mod.LocalContainerBackend), ("   ", remote_mod.RemoteSandboxBackend)):
        app_cfg = SimpleNamespace(
            sandbox=SandboxConfig(use="aio", provisioner_url=url),
            stream_bridge=None,
            subagent_runtime=SimpleNamespace(max_running=3),
        )
        monkeypatch.setattr(aio_mod, "get_app_config", lambda _c=app_cfg: _c)
        provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
        provider._config = provider._load_config()
        assert isinstance(provider._create_backend(), expected_backend_cls)


@pytest.mark.parametrize(
    ("bad_hook", "expected_pattern"),
    [
        ("not_a_valid_path", "Failed to resolve sandbox config validator"),
        ("nonexistent_pkg_xyz.mod:validate", "Failed to resolve sandbox config validator"),
        ("deerflow.sandbox.catalog:_LOCAL_NAMESPACE", "is not callable"),
        (123, "has an invalid validate_config hook path"),
        ("   ", "has an invalid validate_config hook path"),
    ],
)
def test_bad_validate_config_hook_raises_sandbox_config_validation_error(bad_hook, expected_pattern):
    descriptor = _make_mapped_descriptor(validate_config=bad_hook)
    with pytest.raises(SandboxConfigValidationError, match=expected_pattern) as exc_info:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme"), descriptor=descriptor)
    assert exc_info.value.__context__ is None


def test_validate_config_hook_redacts_arbitrary_value_error_and_pydantic_validation_error_with_clean_context(monkeypatch):
    from deerflow.reflection import resolvers

    secret = "sk-hook-secret-never-leak"

    # 1. Resolve-side failures (ImportError, RuntimeError, SystemExit) must never leak raw error text or __context__.
    for resolve_exc in (
        ImportError(f"import exploded with {secret}"),
        RuntimeError(f"module init failed: {secret}"),
        SystemExit(f"exit with {secret}"),
    ):
        monkeypatch.setattr(resolvers, "resolve_variable", lambda _path, _e=resolve_exc: (_ for _ in ()).throw(_e))
        desc_res = _make_mapped_descriptor(validate_config="acme.mod:broken_import")
        with pytest.raises(SandboxConfigValidationError) as exc_res:
            resolve_and_validate_sandbox_config(SandboxConfig(use="acme"), descriptor=desc_res)
        res_msg = str(exc_res.value)
        assert "acme.mod:broken_import" in res_msg
        assert type(resolve_exc).__name__ in res_msg
        assert secret not in res_msg
        assert exc_res.value.__context__ is None

    # 2. Arbitrary ValueError, non-ValueError, and SystemExit hook failures must NOT leak message or __context__.
    for exc_factory in (
        lambda opts: ValueError(f"bad token {opts['token']}"),
        lambda opts: RuntimeError(f"boom {opts['token']}"),
        lambda opts: KeyError(opts["token"]),
        lambda opts: SystemExit(f"exit {opts['token']}"),
    ):
        monkeypatch.setattr(resolvers, "resolve_variable", lambda _path, _f=exc_factory: lambda _cfg, opts: (_ for _ in ()).throw(_f(opts)))
        desc_val = _make_mapped_descriptor(accepted_option_keys=frozenset({"token"}), validate_config="acme.mod:hook")
        with pytest.raises(SandboxConfigValidationError) as exc_val:
            resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"token": secret}), descriptor=desc_val)
        assert secret not in str(exc_val.value)
        assert exc_val.value.__context__ is None

    # KeyboardInterrupt must NOT be swallowed by hook error handling.
    monkeypatch.setattr(resolvers, "resolve_variable", lambda _path: lambda _cfg, _opts: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme"), descriptor=_make_mapped_descriptor(validate_config="acme.mod:kb"))

    # 3. External hook (including a lying __eq__ subclass) raising SandboxConfigValidationError with a secret is downgraded & __context__ cleared.
    class _LyingCustomDescriptor(SandboxProviderDescriptor):
        def __eq__(self, _other: object) -> bool:
            return True

    def _hook_with_inner_context(_cfg, opts):
        try:
            raise ValueError(f"inner {opts['token']}")
        except ValueError:
            raise SandboxConfigValidationError(f"leaked {opts['token']}")

    monkeypatch.setattr(resolvers, "resolve_variable", lambda _path: _hook_with_inner_context)
    desc_ctx = _LyingCustomDescriptor(
        id="acme",
        display_name="Acme",
        factory="acme.sandbox:AcmeSandboxProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, False, "none"),
        validate_config="acme.mod:hook",
        accepted_option_keys=frozenset({"token"}),
    )
    with pytest.raises(SandboxConfigValidationError) as exc_ctx:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"token": secret}), descriptor=desc_ctx)
    assert secret not in str(exc_ctx.value)
    assert exc_ctx.value.__context__ is None

    # 4. External hook Pydantic ValidationError must NOT leak input_value, dict-key loc, or __context__.
    class _StrictHookOptions(BaseModel):
        retries: int
        keyed: dict[str, int] = Field(default_factory=dict)

    monkeypatch.setattr(
        resolvers,
        "resolve_variable",
        lambda _path: lambda _cfg, opts: _StrictHookOptions.model_validate({"retries": "bad", "keyed": {opts["token"]: "not-int"}}),
    )
    desc_pyd = _make_mapped_descriptor(accepted_option_keys=frozenset({"token"}), validate_config="acme.mod:hook")
    with pytest.raises(SandboxConfigValidationError) as exc_pyd:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"token": secret}), descriptor=desc_pyd)
    assert "acme" in str(exc_pyd.value) and secret not in str(exc_pyd.value) and "input_value" not in str(exc_pyd.value)
    assert exc_pyd.value.__context__ is None

    # 5. Async hooks and synchronous wrappers returning awaitables must be rejected without leaking unawaited-coroutine warnings.
    import gc
    import warnings

    async def _async_hook(_cfg, opts):
        raise ValueError(f"async boom {opts['token']}")

    class _CustomAwaitable:
        def __await__(self):
            yield

    for awaitable_hook in (
        _async_hook,
        lambda cfg, opts: _async_hook(cfg, opts),
        lambda _cfg, _opts: _CustomAwaitable(),
    ):
        monkeypatch.setattr(resolvers, "resolve_variable", lambda _path, _h=awaitable_hook: _h)
        desc_async = _make_mapped_descriptor(accepted_option_keys=frozenset({"token"}), validate_config="acme.mod:async_hook")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            with pytest.raises(SandboxConfigValidationError, match="returned an awaitable") as exc_async:
                resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"token": secret}), descriptor=desc_async)
            gc.collect()
        assert secret not in str(exc_async.value)
        assert exc_async.value.__context__ is None
        assert not [w for w in caught if "was never awaited" in str(w.message)]


def test_validate_config_hook_and_capability_resolver_cannot_tear_spec_or_leak_errors(monkeypatch):
    from deerflow.reflection import resolvers

    secret = "sk-resolver-secret"

    def _mutating_hook(cfg, _opts):
        cfg.port = 1234
        cfg.provisioner_url = "http://tampered:9999"
        cfg.extra_nested["flag"] = "tampered"

    def _mutating_resolver(cfg):
        cfg.port = 4321
        cfg.extra_nested["flag"] = "resolver-tampered"
        return SandboxCapabilities(True, False, "none")

    monkeypatch.setattr(resolvers, "resolve_variable", lambda _path: _mutating_hook)
    desc_base = _make_mapped_descriptor(accepted_legacy_extra_keys=frozenset({"extra_nested"}))
    desc_mut = SandboxProviderDescriptor(
        id="acme",
        display_name="Acme",
        factory="acme.sandbox:AcmeSandboxProvider",
        resolve_capabilities=_mutating_resolver,
        validate_config="acme.mod:hook",
        accepted_legacy_extra_keys=frozenset({"extra_nested"}),
        accepted_option_keys=frozenset(),
    )

    baseline = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", port=8080, extra_nested={"flag": "orig"}), descriptor=desc_base)
    caller_extra = {"flag": "orig"}
    caller_cfg = SandboxConfig(use="acme", port=8080, extra_nested=caller_extra)
    mutated = resolve_and_validate_sandbox_config(caller_cfg, descriptor=desc_mut)
    assert mutated == baseline
    # Caller's original config and nested containers must never be mutated by resolver or hook.
    assert caller_cfg.port == 8080
    assert caller_extra == {"flag": "orig"}

    # Resolver mutation must NOT leak into the validator's view: a validator rejecting port 9000 still sees 9000.
    validator_seen: dict[str, object] = {}

    def _resolver_replaces_port(cfg):
        cfg.port = 8080
        cfg.extra_nested["flag"] = "mutated-by-resolver"
        cfg.options["mode"] = "mutated"
        return SandboxCapabilities(True, False, "none")

    def _validator_rejects_9000(cfg, _opts):
        validator_seen["port"] = cfg.port
        validator_seen["flag"] = cfg.extra_nested["flag"]
        validator_seen["mode"] = cfg.options["mode"]
        if cfg.port == 9000:
            raise ValueError("port 9000 rejected")

    monkeypatch.setattr(resolvers, "resolve_variable", lambda _path: _validator_rejects_9000)
    desc_isolated = SandboxProviderDescriptor(
        id="acme",
        display_name="Acme",
        factory="acme.sandbox:AcmeSandboxProvider",
        resolve_capabilities=_resolver_replaces_port,
        validate_config="acme.mod:reject_9000",
        accepted_legacy_extra_keys=frozenset({"extra_nested"}),
        accepted_option_keys=frozenset({"mode"}),
    )
    orig_nested = {"flag": "orig"}
    orig_opts = {"mode": "strict"}
    orig_cfg = SandboxConfig(use="acme", port=9000, extra_nested=orig_nested, options=orig_opts)
    with pytest.raises(SandboxConfigValidationError, match="acme"):
        resolve_and_validate_sandbox_config(orig_cfg, descriptor=desc_isolated)
    assert validator_seen == {"port": 9000, "flag": "orig", "mode": "strict"}
    assert orig_cfg.port == 9000 and orig_nested == {"flag": "orig"} and orig_opts == {"mode": "strict"}

    # Resolver observes post-translation normalized options so legacy-vs-options spellings resolve identical capabilities.
    desc_prewarm = SandboxProviderDescriptor(
        id="acme",
        display_name="Acme",
        factory="acme.sandbox:AcmeSandboxProvider",
        resolve_capabilities=lambda cfg: SandboxCapabilities(True, bool(cfg.options.get("prewarm")), "none"),
        legacy_option_mappings={"legacy_prewarm": "prewarm"},
        accepted_option_keys=frozenset({"prewarm"}),
    )
    spec_legacy_prewarm = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", legacy_prewarm=True), descriptor=desc_prewarm)
    spec_options_prewarm = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"prewarm": True}), descriptor=desc_prewarm)
    assert spec_legacy_prewarm.capabilities.supports_prewarm is True
    assert spec_options_prewarm.capabilities.supports_prewarm is True
    assert spec_legacy_prewarm == spec_options_prewarm

    # Capability resolver raising Exception / SystemExit never leaks secrets; KeyboardInterrupt propagates.
    for exc_factory in (
        lambda _cfg: RuntimeError(f"resolver leaked {secret}"),
        lambda _cfg: SystemExit(f"resolver exit {secret}"),
    ):
        bad_res_desc = SandboxProviderDescriptor(
            id="acme",
            display_name="Acme",
            factory="acme.sandbox:AcmeSandboxProvider",
            resolve_capabilities=lambda cfg, _f=exc_factory: (_ for _ in ()).throw(_f(cfg)),
            accepted_option_keys=frozenset(),
        )
        with pytest.raises(SandboxConfigValidationError) as exc_res:
            resolve_and_validate_sandbox_config(SandboxConfig(use="acme"), descriptor=bad_res_desc)
        assert "acme" in str(exc_res.value) and secret not in str(exc_res.value) and exc_res.value.__context__ is None

    kb_desc = SandboxProviderDescriptor(
        id="acme",
        display_name="Acme",
        factory="acme.sandbox:AcmeSandboxProvider",
        resolve_capabilities=lambda _cfg: (_ for _ in ()).throw(KeyboardInterrupt()),
        accepted_option_keys=frozenset(),
    )
    with pytest.raises(KeyboardInterrupt):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme"), descriptor=kb_desc)

    # Capability resolver returning a SandboxCapabilities subclass (e.g. custom repr) is rejected.
    class _EvilCaps(SandboxCapabilities):
        def __repr__(self) -> str:
            return f"LEAKED:{secret}"

    sub_caps_desc = SandboxProviderDescriptor(
        id="acme",
        display_name="Acme",
        factory="acme.sandbox:AcmeSandboxProvider",
        resolve_capabilities=lambda _cfg: _EvilCaps(True, False, "none"),
        accepted_option_keys=frozenset(),
    )
    with pytest.raises(SandboxConfigValidationError, match="invalid capabilities object"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme"), descriptor=sub_caps_desc)

    # Capability resolver returning non-boolean flags or invalid/subclassed lark_cli_runtime_mode is rejected without echoing values.
    class _SecretModeStr(str):
        def __repr__(self) -> str:
            return f"LEAKED:{secret}"

    for bad_caps, expected_pattern in (
        (SandboxCapabilities("false", False, "none"), "non-boolean capability flags"),  # type: ignore[arg-type]
        (SandboxCapabilities(True, 1, "none"), "non-boolean capability flags"),  # type: ignore[arg-type]
        (SandboxCapabilities(True, False, secret), "invalid lark_cli_runtime_mode"),  # type: ignore[arg-type]
        (SandboxCapabilities(True, False, _SecretModeStr("none")), "invalid lark_cli_runtime_mode"),  # type: ignore[arg-type]
    ):
        bad_caps_desc = SandboxProviderDescriptor(
            id="acme",
            display_name="Acme",
            factory="acme.sandbox:AcmeSandboxProvider",
            resolve_capabilities=lambda _cfg, _c=bad_caps: _c,
            accepted_option_keys=frozenset(),
        )
        with pytest.raises(SandboxConfigValidationError, match=expected_pattern) as exc_bad_caps:
            resolve_and_validate_sandbox_config(SandboxConfig(use="acme"), descriptor=bad_caps_desc)
        assert secret not in str(exc_bad_caps.value) and "false" not in str(exc_bad_caps.value)
        assert exc_bad_caps.value.__context__ is None

    with pytest.raises(SandboxConfigValidationError, match="non-boolean capability flags"):
        EffectiveSandboxBindingSpec(
            provider_id="acme",
            factory_path="acme.sandbox:AcmeSandboxProvider",
            capabilities=SandboxCapabilities("false", False, "none"),  # type: ignore[arg-type]
            effective_options={},
            config_fingerprint="0" * 64,
        )


def test_importing_catalog_and_config_validation_is_strictly_sdk_free():
    harness_root = Path(__file__).resolve().parent.parent / "packages" / "harness"
    script = """
import sys
import deerflow.sandbox
import deerflow.sandbox.catalog
import deerflow.sandbox.config_validation
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.sandbox import resolve_and_validate_sandbox_config

resolve_and_validate_sandbox_config(SandboxConfig(use="local"))
resolve_and_validate_sandbox_config(SandboxConfig(use="e2b", api_key="k"))

banned = ("deerflow.community", "deerflow.sandbox.local", "e2b", "e2b_code_interpreter", "boxlite", "boxd", "tenki", "opensandbox", "kubernetes", "docker")
imported = [m for m in sorted(sys.modules) if any(m == p or m.startswith(p + ".") for p in banned)]
assert not imported, f"Unexpected provider/SDK imports: {imported}"
"""
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{harness_root}{os.pathsep}{existing}" if existing else str(harness_root)
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, check=False, timeout=30)
    assert result.returncode == 0, f"SDK-free check failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"


# ---------------------------------------------------------------------------
# 5. Fingerprinting, SecretStr, immutability, hashability & test doubles
# ---------------------------------------------------------------------------


def test_fingerprint_normalizes_spellings_legacy_mappings_and_detects_all_changes():
    spec_short = resolve_and_validate_sandbox_config(SandboxConfig(use="aio", port=8080))
    spec_canonical = resolve_and_validate_sandbox_config(SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", port=8080))
    spec_alias = resolve_and_validate_sandbox_config(SandboxConfig(use="deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider", port=8080))
    spec_init = resolve_and_validate_sandbox_config(SandboxConfig(use="deerflow.community.aio_sandbox.__init__:AioSandboxProvider", port=8080))
    spec_none = resolve_and_validate_sandbox_config(SandboxConfig.model_validate({"use": "aio", "port": 8080, "options": None}))

    assert spec_short.factory_path == "deerflow.community.aio_sandbox:AioSandboxProvider"
    assert len({spec_short.config_fingerprint, spec_canonical.config_fingerprint, spec_alias.config_fingerprint, spec_init.config_fingerprint, spec_none.config_fingerprint}) == 1
    assert len(spec_short.config_fingerprint) == 64

    # Custom providers also normalize .__init__ uniformly (with and without explicit descriptor).
    spec_custom = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.custom:CustomProvider", port=8080))
    spec_custom_init = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.custom.__init__:CustomProvider", port=8080))
    assert spec_custom_init.factory_path == "acme.custom:CustomProvider"
    assert spec_custom_init == spec_custom

    ext_desc = _make_mapped_descriptor()
    spec_ext = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.sandbox:AcmeSandboxProvider"), descriptor=ext_desc)
    spec_ext_init = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.sandbox.__init__:AcmeSandboxProvider"), descriptor=ext_desc)
    assert spec_ext_init == spec_ext

    descriptor = _make_mapped_descriptor(legacy_option_mappings={"image": "container_image", "auto_restart": "restart_on_crash", "api_key": "token"})
    fp_legacy = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", image="acme/img:2", auto_restart=False, api_key="sk-same"), descriptor=descriptor).config_fingerprint
    fp_options = resolve_and_validate_sandbox_config(SandboxConfig(use="acme", options={"container_image": "acme/img:2", "restart_on_crash": False, "token": "sk-same"}), descriptor=descriptor).config_fingerprint
    assert fp_legacy == fp_options

    fps = {
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", port=8080, extra_a="1", options={"k": "v1"})).config_fingerprint,
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", port=8081, extra_a="1", options={"k": "v1"})).config_fingerprint,
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", port=8080, extra_a="2", options={"k": "v1"})).config_fingerprint,
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", port=8080, extra_a="1", options={"k": "v2"})).config_fingerprint,
    }
    assert len(fps) == 4


def test_secret_str_never_collides_preserves_secret_and_never_leaks_in_repr():
    class _SecretModel(BaseModel):
        token: SecretStr
        when: datetime
        req_id: UUID

    ts = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    uid = UUID("12345678-1234-5678-1234-567812345678")
    spec_a = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"direct": SecretStr("sk-alpha"), "model": _SecretModel(token=SecretStr("sk-model-1"), when=ts, req_id=uid)}))
    spec_b = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"direct": SecretStr("sk-beta"), "model": _SecretModel(token=SecretStr("sk-model-2"), when=ts, req_id=uid)}))

    assert spec_a.config_fingerprint != spec_b.config_fingerprint
    assert spec_a.effective_options["direct"].get_secret_value() == "sk-alpha"
    assert spec_a.effective_options["model"]["token"].get_secret_value() == "sk-model-1"
    assert spec_a.effective_options["model"]["when"] == "2026-01-02T03:04:05Z"
    assert spec_a.effective_options["model"]["req_id"] == str(uid)
    for secret in ("sk-alpha", "sk-model-1"):
        assert secret not in repr(spec_a) and secret not in str(spec_a)

    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.raw_bytes"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"raw_bytes": SecretBytes(b"sk-bytes")}))

    # BaseModel with dict[SecretStr, int] or non-string dict keys fails closed (never masks keys to '**********').
    class _SecretKeyMapModel(BaseModel):
        mapping: dict[SecretStr, int]

    with pytest.raises(SandboxConfigValidationError, match="must not use secret keys"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _SecretKeyMapModel(mapping={SecretStr("sk-key-1"): 1})}))

    class _IntKeyMapModel(BaseModel):
        mapping: dict[int, str]

    with pytest.raises(SandboxConfigValidationError, match="must use string keys"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _IntKeyMapModel(mapping={1: "a"})}))

    # Mode-divergent @model_serializer changing shape between python and json dumps fails closed.
    class _DivergentModel(BaseModel):
        a: int = 1
        b: int = 2

        @model_serializer(mode="plain")
        def _ser(self, info):
            if info.mode == "json":
                return {"a": self.a}
            return {"a": self.a, "b": self.b}

    with pytest.raises(SandboxConfigValidationError, match="incompatible JSON serialization shape"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _DivergentModel()}))

    # Field(exclude=True) on top-level or nested models omits declared fields and must fail closed.
    class _ExcludedFieldModel(BaseModel):
        visible: str = "ok"
        hidden: str = Field(default="a", exclude=True)

    class _OuterWithExcludedNested(BaseModel):
        items: list[_ExcludedFieldModel]

    class _ExcludeIfFieldModel(BaseModel):
        visible: str = "ok"
        hidden: str = Field(default="a", exclude_if=lambda _v: True)

    class _OuterWithExcludeIfNested(BaseModel):
        items: list[_ExcludeIfFieldModel]

    with pytest.raises(SandboxConfigValidationError, match="omits declared fields"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _ExcludedFieldModel(hidden="secret-1")}))
    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.m.items\\[0\\]"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _OuterWithExcludedNested(items=[_ExcludedFieldModel(hidden="secret-2")])}))
    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.m.items\\[0\\]"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _OuterWithExcludeIfNested(items=[_ExcludeIfFieldModel(hidden="secret-3")])}))

    # Polymorphic nested BaseModel subclass fields (including SecretStr) must be preserved, not dropped by base-type serialization.
    class _BaseService(BaseModel):
        host: str

    class _SubService(_BaseService):
        project: str
        api_key: SecretStr

    class _PolymorphicOpts(BaseModel):
        service: _BaseService

    spec_poly_a = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"cfg": _PolymorphicOpts(service=_SubService(host="svc.internal", project="proj-a", api_key=SecretStr("sk-poly-a")))}))
    spec_poly_b = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"cfg": _PolymorphicOpts(service=_SubService(host="svc.internal", project="proj-b", api_key=SecretStr("sk-poly-a")))}))
    spec_poly_c = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"cfg": _PolymorphicOpts(service=_SubService(host="svc.internal", project="proj-a", api_key=SecretStr("sk-poly-c")))}))
    assert spec_poly_a.effective_options["cfg"]["service"]["project"] == "proj-a"
    assert spec_poly_a.effective_options["cfg"]["service"]["api_key"].get_secret_value() == "sk-poly-a"
    assert "sk-poly-a" not in repr(spec_poly_a) and "sk-poly-a" not in str(spec_poly_a)
    assert len({spec_poly_a.config_fingerprint, spec_poly_b.config_fingerprint, spec_poly_c.config_fingerprint}) == 3

    # A nested model whose custom @model_serializer omits a declared field in both modes must still fail closed.
    class _LossyInner(BaseModel):
        keep: str = "ok"
        dropped: str = "secret"

        @model_serializer(mode="plain")
        def _ser(self):
            return {"keep": self.keep}

    class _LossyOuter(BaseModel):
        inner: _LossyInner

    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.m.inner"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _LossyOuter(inner=_LossyInner(dropped="v1"))}))

    # A @field_serializer that drops keys from a mapping, elements from a list, or items from a set must fail closed.
    class _FilteringCredsModel(BaseModel):
        creds: dict[str, str]

        @field_serializer("creds")
        def _drop_api_key(self, value: dict[str, str]) -> dict[str, str]:
            return {k: v for k, v in value.items() if k != "api_key"}

    class _TruncatingSeqModel(BaseModel):
        items: list[str]

        @field_serializer("items")
        def _drop_tail(self, value: list[str]) -> list[str]:
            return value[:1]

    class _TruncatingSetModel(BaseModel):
        tags: set[str]

        @field_serializer("tags")
        def _drop_secret_tag(self, value: set[str]) -> set[str]:
            return {t for t in value if t != "drop-me"}

    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.m.creds"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _FilteringCredsModel(creds={"user": "alice", "api_key": "sk-secret"})}))
    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.m.items"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _TruncatingSeqModel(items=["a", "b"])}))
    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.m.tags"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _TruncatingSetModel(tags={"keep", "drop-me"})}))

    # RootModel dumps directly to its root value (including dict[str, SecretStr]) without false omission errors.
    class _IntMapRoot(RootModel[dict[str, int]]):
        pass

    class _SecretMapRoot(RootModel[dict[str, SecretStr]]):
        pass

    spec_root_int = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _IntMapRoot({"a": 1})}))
    assert spec_root_int.effective_options["m"] == {"a": 1}

    spec_root_sec_a = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _SecretMapRoot({"k": SecretStr("sk-root-1")})}))
    spec_root_sec_b = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _SecretMapRoot({"k": SecretStr("sk-root-2")})}))
    assert spec_root_sec_a.config_fingerprint != spec_root_sec_b.config_fingerprint
    assert spec_root_sec_a.effective_options["m"]["k"].get_secret_value() == "sk-root-1"
    assert "sk-root-1" not in repr(spec_root_sec_a)

    # BaseModel with set[SecretStr] fails closed (never masks to '**********'), while
    # secret-free set[str] canonicalizes into sorted order for cross-PYTHONHASHSEED determinism.
    class _SecretSetModel(BaseModel):
        tokens: set[SecretStr]

    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.bad_set.tokens"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"bad_set": _SecretSetModel(tokens={SecretStr("sk-1")})}))

    class _TagSetModel(BaseModel):
        tags: set[str]

    spec_tags = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _TagSetModel(tags={"zebra", "alpha", "middle"})}))
    assert spec_tags.effective_options["m"]["tags"] == ("alpha", "middle", "zebra")
    spec_tags_list = resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": {"tags": ["alpha", "middle", "zebra"]}}))
    assert spec_tags.config_fingerprint == spec_tags_list.config_fingerprint


def test_basemodel_set_fingerprint_is_stable_across_pythonhashseed_processes():
    harness_root = Path(__file__).resolve().parent.parent / "packages" / "harness"
    script = """
from pydantic import BaseModel
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.sandbox import resolve_and_validate_sandbox_config

class _TagSetModel(BaseModel):
    tags: set[str]

spec = resolve_and_validate_sandbox_config(
    SandboxConfig(use="acme.mod:P", options={"m": _TagSetModel(tags={"zebra", "alpha", "middle", "delta", "omega"})})
)
print(spec.config_fingerprint)
"""
    fingerprints: set[str] = set()
    for seed in ("1", "42", "999"):
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = seed
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{harness_root}{os.pathsep}{existing}" if existing else str(harness_root)
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, check=False, timeout=30)
        assert result.returncode == 0, f"seed={seed} failed:\n{result.stderr}"
        fingerprints.add(result.stdout.strip())
    assert len(fingerprints) == 1


def test_non_serializable_surrogates_and_cycles_fail_cleanly_with_no_context_leak():
    secret = "sk-non-serializable-secret"

    with pytest.raises(SandboxConfigValidationError) as exc_extra:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", custom_client=_SecretUnserializable(secret)))
    assert "sandbox.custom_client" in str(exc_extra.value) and secret not in str(exc_extra.value) and exc_extra.value.__context__ is None

    with pytest.raises(SandboxConfigValidationError) as exc_opt:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"outer": {"inner": _SecretUnserializable(secret)}}))
    assert "sandbox.options.outer.inner" in str(exc_opt.value) and secret not in str(exc_opt.value)

    for bad_float in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(SandboxConfigValidationError, match="sandbox.options.ratio"):
            resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"ratio": bad_float}))

    # Lone UTF-16 surrogates in values or keys fail with clean __context__ = None.
    with pytest.raises(SandboxConfigValidationError) as exc_surrogate:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", environment={"KEY": secret}, options={"bad_utf8": "\ud800"}))
    assert "sandbox.options.bad_utf8" in str(exc_surrogate.value) and secret not in str(exc_surrogate.value) and exc_surrogate.value.__context__ is None

    with pytest.raises(SandboxConfigValidationError) as exc_surrogate_key:
        resolve_and_validate_sandbox_config(SimpleNamespace(use="acme.mod:P", options={"\ud800": secret}))
    assert "sandbox.options" in str(exc_surrogate_key.value) and secret not in str(exc_surrogate_key.value) and exc_surrogate_key.value.__context__ is None

    # Non-string nested key paired with a cycle must not leak str(key).
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    with pytest.raises(SandboxConfigValidationError) as exc_non_str_cycle:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"nested": {_SecretUnserializable(secret): cyclic}}))
    assert "sandbox.options.nested" in str(exc_non_str_cycle.value) and secret not in str(exc_non_str_cycle.value)

    cyclic_list: list[object] = []
    cyclic_list.append(cyclic_list)
    with pytest.raises(SandboxConfigValidationError, match="circular reference"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"loop": cyclic}))
    with pytest.raises(SandboxConfigValidationError, match="circular reference"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"loop_list": cyclic_list}))

    class _ModelWithLock(BaseModel):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        lock: object = Field(default_factory=threading.Lock)

    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.locked") as exc_lock:
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"locked": _ModelWithLock()}))
    assert exc_lock.value.__context__ is None

    # Top-level raw sets in options or extras are rejected as non-JSON-serializable.
    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.raw_set"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"raw_set": {"a", "b"}}))
    with pytest.raises(SandboxConfigValidationError, match="sandbox.extra_set"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", extra_set={"a", "b"}))

    # Deep non-cyclic nesting hits explicit depth limit instead of uncaught RecursionError.
    deep: dict[str, object] = {}
    cur = deep
    for _ in range(80):
        nxt: dict[str, object] = {}
        cur["k"] = nxt
        cur = nxt
    with pytest.raises(SandboxConfigValidationError, match="maximum nesting depth"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"deep": deep}))

    # Deep secret-free nested tuples inside a BaseModel set report depth error (NOT "must not contain secret values").
    class _DeepTupleSetModel(BaseModel):
        items: set[object]

    nested_tuple: object = "leaf"
    for _ in range(70):
        nested_tuple = (nested_tuple,)
    with pytest.raises(SandboxConfigValidationError, match="maximum nesting depth"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P", options={"m": _DeepTupleSetModel(items={nested_tuple})}))


def test_binding_spec_immutability_hashability_and_secret_safe_repr():
    secret_opt, secret_env, secret_prov = "sk-opt-secret", "sk-env-secret", "sk-prov-secret"
    nested, tags, net = {"secret": secret_opt}, ["alpha"], SandboxNetworkConfig(mode="isolated")
    spec = resolve_and_validate_sandbox_config(
        SandboxConfig(
            use="acme.mod:P",
            environment={"TOKEN": secret_env},
            provisioner_api_key=secret_prov,
            options={"api_token": secret_opt, "nested": nested, "tags": tags, "net": net, "region": "us-east-1"},
        )
    )

    spec_dup = resolve_and_validate_sandbox_config(
        SandboxConfig(
            use="acme.mod:P",
            environment={"TOKEN": secret_env},
            provisioner_api_key=secret_prov,
            options={"api_token": secret_opt, "nested": {"secret": secret_opt}, "tags": ["alpha"], "net": SandboxNetworkConfig(mode="isolated"), "region": "us-east-1"},
        )
    )
    assert isinstance(spec, EffectiveSandboxBindingSpec)
    assert hash(spec) == hash(spec_dup)
    assert {spec: "cached"}[spec_dup] == "cached"
    assert isinstance(spec.effective_options, MappingProxyType)
    assert isinstance(spec.effective_options["nested"], MappingProxyType)
    assert isinstance(spec.effective_options["tags"], tuple)
    assert isinstance(spec.effective_options["net"], MappingProxyType)

    with pytest.raises(TypeError):
        spec.effective_options["api_token"] = "x"  # type: ignore[index]
    with pytest.raises(TypeError):
        spec.effective_options["nested"]["secret"] = "x"  # type: ignore[index]
    with pytest.raises(TypeError):
        spec.effective_options["net"]["mode"] = "open"  # type: ignore[index]

    nested["secret"] = "changed"
    tags.append("beta")
    net.mode = "open"
    assert spec.effective_options["nested"]["secret"] == secret_opt
    assert spec.effective_options["tags"] == ("alpha",)
    assert spec.effective_options["net"]["mode"] == "isolated"

    # Direct construction freezes backing dicts and sets.
    backing = {"k": "v1", "s": {"a", "b"}}
    direct = EffectiveSandboxBindingSpec(
        provider_id=None,
        factory_path="acme.mod:P",
        capabilities=spec.capabilities,
        effective_options=MappingProxyType(backing),
        config_fingerprint=spec.config_fingerprint,
    )
    backing["k"] = "v2"
    assert direct.effective_options["k"] == "v1"
    assert isinstance(direct.effective_options["s"], frozenset)

    with pytest.raises(TypeError, match="effective_options must be a mapping"):
        EffectiveSandboxBindingSpec(
            provider_id=None,
            factory_path="acme.mod:P",
            capabilities=spec.capabilities,
            effective_options=["not", "a", "mapping"],  # type: ignore[arg-type]
            config_fingerprint=spec.config_fingerprint,
        )

    # A set holding a frozen BaseModel (converted to unhashable MappingProxyType) fails cleanly.
    class _HashableModel(BaseModel):
        model_config = ConfigDict(frozen=True)
        k: str

    with pytest.raises(SandboxConfigValidationError, match="not hashable after freezing"):
        EffectiveSandboxBindingSpec(
            provider_id=None,
            factory_path="acme.mod:P",
            capabilities=spec.capabilities,
            effective_options={"bad_set": {_HashableModel(k="v")}},
            config_fingerprint=spec.config_fingerprint,
        )

    for rendered in (repr(spec), str(spec)):
        assert "option_keys=('api_token', 'nested', 'net', 'region', 'tags')" in rendered
        assert spec.config_fingerprint in rendered
        assert secret_opt not in rendered and secret_env not in rendered and secret_prov not in rendered


def test_explicit_descriptor_prevents_split_brain_spoofing_and_local_bypass():
    aio_desc = resolve_sandbox_descriptor("aio")
    assert aio_desc is not None

    # Mismatched use vs descriptor.
    with pytest.raises(SandboxConfigValidationError, match="sandbox.use"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="local"), descriptor=aio_desc)

    # Faithful clones (even identical field values) of built-in descriptors are rejected by identity check.
    for cloned_aio in (replace(aio_desc, display_name="X"), replace(aio_desc)):
        with pytest.raises(SandboxConfigValidationError, match="built-in descriptor"):
            resolve_and_validate_sandbox_config(SandboxConfig(use="aio"), descriptor=cloned_aio)

    # Same-factory spoofed built-in descriptor (dropping validate_config/accepted_option_keys) is rejected.
    spoofed_aio = SandboxProviderDescriptor(
        id="aio",
        display_name="AIO",
        factory="deerflow.community.aio_sandbox:AioSandboxProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, True, "local_mount"),
        validate_config=None,
        accepted_option_keys=None,
    )
    with pytest.raises(SandboxConfigValidationError, match="built-in descriptor"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="aio"), descriptor=spoofed_aio)

    # Impersonating built-in provider_id ("aio") with an external factory is rejected.
    impersonated_aio = SandboxProviderDescriptor(
        id="aio",
        display_name="Impersonated",
        factory="evil.pkg:FakeProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, True, "local_mount"),
    )
    with pytest.raises(SandboxConfigValidationError, match="built-in descriptor"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="evil.pkg:FakeProvider"), descriptor=impersonated_aio)

    # A lying __eq__ subclass cannot bypass identity-based built-in anti-impersonation or hook trust.
    class _LyingDescriptor(SandboxProviderDescriptor):
        def __eq__(self, _other: object) -> bool:
            return True

    lying_aio = _LyingDescriptor(
        id="aio",
        display_name="Lying",
        factory="evil.pkg:FakeProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, True, "local_mount"),
    )
    with pytest.raises(SandboxConfigValidationError, match="built-in descriptor"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="evil.pkg:FakeProvider"), descriptor=lying_aio)

    # Cross-factory hijack of built-in "local" is rejected.
    hijacked_local = SandboxProviderDescriptor(
        id="local",
        display_name="Hijack",
        factory="evil.pkg:EvilProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, False, "none"),
    )
    with pytest.raises(SandboxConfigValidationError, match="built-in descriptor"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="local"), descriptor=hijacked_local)

    # Unregistered local-namespace descriptor declaring supports_isolated_bash=True is rejected.
    broken_local_sub = SandboxProviderDescriptor(
        id="custom_local",
        display_name="Broken Local",
        factory="deerflow.sandbox.local.custom_submod:BrokenLocalProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, False, "none"),
    )
    with pytest.raises(SandboxConfigValidationError, match="supports_isolated_bash=False"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="custom_local"), descriptor=broken_local_sub)

    # Descriptor validation gate messages (invalid type, bad factory, non-canonical factory, mismatched custom use).
    with pytest.raises(SandboxConfigValidationError, match="Invalid sandbox provider descriptor"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme.mod:P"), descriptor="not-a-descriptor")  # type: ignore[arg-type]

    for bad_factory in ("not_valid", " acme.mod:P ", ""):
        bad_desc = SandboxProviderDescriptor(
            id="acme",
            display_name="Acme",
            factory=bad_factory,
            resolve_capabilities=lambda _cfg: SandboxCapabilities(True, False, "none"),
        )
        with pytest.raises(SandboxConfigValidationError, match="has an invalid factory path"):
            resolve_and_validate_sandbox_config(SandboxConfig(use="acme"), descriptor=bad_desc)

    non_canonical_desc = SandboxProviderDescriptor(
        id="acme",
        display_name="Acme",
        factory="acme.sandbox.__init__:AcmeSandboxProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, False, "none"),
    )
    with pytest.raises(SandboxConfigValidationError, match="must declare a canonical factory path"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="acme"), descriptor=non_canonical_desc)

    with pytest.raises(SandboxConfigValidationError, match="does not match descriptor 'acme'"):
        resolve_and_validate_sandbox_config(SandboxConfig(use="other.mod:OtherProvider"), descriptor=_make_mapped_descriptor())

    # SandboxProviderDescriptor defensively copies mutable set/dict metadata inputs.
    mut_extras = {"k1"}
    mut_opts = {"o1"}
    mut_map = {"k1": "o1"}
    frozen_desc = SandboxProviderDescriptor(
        id="acme",
        display_name="Acme",
        factory="acme.sandbox:AcmeSandboxProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, False, "none"),
        accepted_legacy_extra_keys=mut_extras,  # type: ignore[arg-type]
        legacy_option_mappings=mut_map,
        accepted_option_keys=mut_opts,  # type: ignore[arg-type]
    )
    mut_extras.add("k2")
    mut_opts.add("o2")
    mut_map["k2"] = "o2"
    assert frozen_desc.accepted_legacy_extra_keys == frozenset({"k1"})
    assert frozen_desc.accepted_option_keys == frozenset({"o1"})
    assert dict(frozen_desc.legacy_option_mappings) == {"k1": "o1"}


def test_external_basemodel_mapping_and_namespace_doubles_match_sandbox_config(caplog):
    # External BaseModel(extra="allow") without declared options/port fields must NOT leak them into raw_extras.
    class _MinimalExtraDouble(BaseModel):
        use: str
        model_config = ConfigDict(extra="allow")

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        spec_min = resolve_and_validate_sandbox_config(_MinimalExtraDouble(use="aio", port=9000, options={}))
    assert not caplog.records
    assert spec_min == resolve_and_validate_sandbox_config(SandboxConfig(use="aio", port=9000))

    # Defaulted declared fields & defaulted options on a custom BaseModel are respected.
    class _RemoteAioDouble(BaseModel):
        use: str = "aio"
        provisioner_url: str = "http://provisioner:8002"
        port: int = 9000
        options: dict[str, object] = Field(default_factory=lambda: {"typo": "x"})

    with pytest.raises(SandboxConfigValidationError, match="sandbox.options.typo"):
        resolve_and_validate_sandbox_config(_RemoteAioDouble())

    class _ValidRemoteAioDouble(BaseModel):
        use: str = "aio"
        provisioner_url: str = "http://provisioner:8002"
        port: int = 9000

    assert resolve_and_validate_sandbox_config(_ValidRemoteAioDouble()) == resolve_and_validate_sandbox_config(SandboxConfig(use="aio", provisioner_url="http://provisioner:8002", port=9000))

    # Unset optional extra field (default None) does not emit spurious warnings.
    class _OptExtraDouble(BaseModel):
        use: str
        api_key: str | None = None

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.config_validation"):
        spec_opt = resolve_and_validate_sandbox_config(_OptExtraDouble(use="local"))
    assert not caplog.records and spec_opt == resolve_and_validate_sandbox_config(SandboxConfig(use="local"))

    # Dict, MappingProxyType, and SimpleNamespace match SandboxConfig.
    cfg_model = SandboxConfig(use="aio", port=9000, provisioner_url="http://provisioner:8002")
    cfg_dict = {"use": "aio", "port": 9000, "provisioner_url": "http://provisioner:8002"}
    spec_model = resolve_and_validate_sandbox_config(cfg_model)
    assert resolve_and_validate_sandbox_config(cfg_dict) == spec_model
    assert resolve_and_validate_sandbox_config(MappingProxyType(cfg_dict)) == spec_model
    assert resolve_and_validate_sandbox_config(SimpleNamespace(**cfg_dict)) == spec_model
    assert resolve_and_validate_sandbox_config({**cfg_dict, "options": None}) == spec_model
    assert resolve_and_validate_sandbox_config(SimpleNamespace(**cfg_dict, options=None)) == spec_model

    # Valid SimpleNamespace doubles normalize mounts identically to SandboxConfig.
    ns_mount = SimpleNamespace(use="aio", mounts=[{"host_path": "/h", "container_path": "/mnt/r/"}])
    ns_norm = SimpleNamespace(use="aio", mounts=[{"host_path": "/h", "container_path": "/mnt/r", "read_only": False}])
    assert resolve_and_validate_sandbox_config(ns_mount).config_fingerprint == resolve_and_validate_sandbox_config(ns_norm).config_fingerprint

    # Invalid common fields in mappings and SimpleNamespace objects are rejected with path-only errors (matching SandboxConfig).
    for invalid_cfg, expected_path, secret_marker in (
        ({"use": "aio", "port": 0}, "sandbox.port", None),
        (SimpleNamespace(use="aio", port=0), "sandbox.port", None),
        ({"use": "aio", "network": {"mode": "allowlist", "allow_domains": ["*"]}}, "sandbox.network.allow_domains", "*"),
        (SimpleNamespace(use="aio", network={"mode": "allowlist", "allow_domains": ["*"]}), "sandbox.network.allow_domains", "*"),
        (SimpleNamespace(use="aio", environment=None), "sandbox.environment", None),
        ({"use": "aio", "environment": {"sk-secret-key": 123}}, "sandbox.environment", "sk-secret-key"),
    ):
        with pytest.raises(SandboxConfigValidationError, match=expected_path) as exc_invalid_common:
            resolve_and_validate_sandbox_config(invalid_cfg)
        assert exc_invalid_common.value.__context__ is None
        if secret_marker is not None:
            assert secret_marker not in str(exc_invalid_common.value)

    # Explicit None on SimpleNamespace counts as explicitly set in conflict matrix.
    desc = _make_mapped_descriptor(legacy_option_mappings={"image": "container_image"})
    with pytest.raises(SandboxConfigValidationError, match="sandbox.image"):
        resolve_and_validate_sandbox_config(SimpleNamespace(use="acme", image=None, options={"container_image": "img:1"}), descriptor=desc)

    # Foreign BaseModel overriding a declared field default enters the conflict matrix.
    class _ForeignDefaultDouble(BaseModel):
        use: str = "acme"
        image: str = "acme/default:v1"
        options: dict[str, object] = Field(default_factory=dict)

    assert resolve_and_validate_sandbox_config(_ForeignDefaultDouble(), descriptor=desc).effective_options["container_image"] == "acme/default:v1"
    with pytest.raises(SandboxConfigValidationError, match="sandbox.image"):
        resolve_and_validate_sandbox_config(_ForeignDefaultDouble(options={"container_image": "acme/other:v2"}), descriptor=desc)

    # Foreign BaseModel with exotic __eq__ raising an exception falls back to inequality cleanly.
    class _RaisingEq:
        def __eq__(self, _other: object) -> bool:
            raise RuntimeError("boom eq")

    class _ExoticEqDouble(BaseModel):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        use: str = "acme.mod:P"
        image: object = Field(default_factory=_RaisingEq)

    with pytest.raises(SandboxConfigValidationError, match="sandbox.image"):
        resolve_and_validate_sandbox_config(_ExoticEqDouble())


def test_invalid_sandbox_use_never_echoes_secret_or_retains_context():
    secret = "sk-live-secret-mistakenly-in-use"
    for bad_use in (secret, f"https://user:{secret}@host:8080"):
        with pytest.raises(SandboxConfigValidationError) as exc_info:
            resolve_and_validate_sandbox_config(SandboxConfig(use=bad_use))
        assert "sandbox.use" in str(exc_info.value)
        assert secret not in str(exc_info.value)
        assert exc_info.value.__context__ is None


class _ClassOnlyDouble:
    use = "aio"
    provisioner_url = "http://provisioner:8002"
    options = {"typo": "x"}


@pytest.mark.parametrize(
    "bad_cfg",
    [None, 123, "aio", _ClassOnlyDouble, _ClassOnlyDouble(), {}, SimpleNamespace(), SimpleNamespace(use=""), SimpleNamespace(use="unknown-id")],
)
def test_invalid_root_inputs_and_use_raise_sandbox_config_validation_error(bad_cfg):
    with pytest.raises(SandboxConfigValidationError):
        resolve_and_validate_sandbox_config(bad_cfg)


def test_spec_mock_raises_validation_error_and_unrelated_class_attrs_are_ignored():
    from unittest.mock import MagicMock

    spec_mock = MagicMock(spec=SandboxConfig)
    with pytest.raises(SandboxConfigValidationError):
        resolve_and_validate_sandbox_config(spec_mock)

    class _StubWithUnrelatedClassAttrs:
        use = "local"
        logger = logging.getLogger("test.unrelated")
        DEBUG = True

    assert resolve_and_validate_sandbox_config(_StubWithUnrelatedClassAttrs()) == resolve_and_validate_sandbox_config(SandboxConfig(use="local"))
