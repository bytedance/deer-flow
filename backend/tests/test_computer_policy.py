"""Tests for Computer Use registration policy and shared deployment predicates."""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

import app.gateway.auth_disabled as gateway_auth_disabled
import deerflow.config.deployment_config as deployment_config
from deerflow.computer.policy import llm_type_of, local_driver_refusal, model_accepts_images, registration_blockers
from deerflow.config.computer_use_config import ComputerLocalDriverConfig, ComputerUseConfig
from deerflow.config.deployment_config import DeploymentConfig, gateway_worker_count
from deerflow.config.hitl_approval_config import HitlApprovalConfig


def _make_config(
    *,
    enabled: bool = True,
    backend: str = "remote_cua",
    allow_agent_install: bool = False,
    hitl_enabled: bool = True,
    always_ask_tools: list[str] | None = None,
    multi_instance: bool = False,
    secrets: dict[str, str] | None = None,
):
    return SimpleNamespace(
        computer_use=ComputerUseConfig(
            enabled=enabled,
            backend=backend,
            local_driver=ComputerLocalDriverConfig(allow_agent_install=allow_agent_install),
            secrets=secrets or {},
        ),
        hitl_approval=HitlApprovalConfig(
            enabled=hitl_enabled,
            always_ask_tools=["computer_session_start"] if always_ask_tools is None else always_ask_tools,
        ),
        deployment=DeploymentConfig(multi_instance=multi_instance),
    )


def test_registration_blockers_matrix(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)

    disabled_blockers = registration_blockers(_make_config(enabled=False, hitl_enabled=False, multi_instance=True))
    assert [b.code for b in disabled_blockers] == ["DISABLED"]

    hitl_off = registration_blockers(_make_config(hitl_enabled=False, always_ask_tools=[]))
    assert [b.code for b in hitl_off] == ["HITL_DISABLED"]

    hitl_off_multi = registration_blockers(_make_config(hitl_enabled=False, always_ask_tools=[], multi_instance=True))
    assert [b.code for b in hitl_off_multi] == ["HITL_DISABLED", "MULTI_PROCESS"]

    missing_start = registration_blockers(_make_config(always_ask_tools=[]))
    assert [b.code for b in missing_start] == ["SESSION_START_NOT_ALWAYS_ASK"]

    missing_install = registration_blockers(_make_config(backend="local_cua_driver", allow_agent_install=True, always_ask_tools=["computer_session_start"]))
    assert [b.code for b in missing_install] == ["INSTALL_NOT_ALWAYS_ASK"]

    install_allowed_present = registration_blockers(
        _make_config(
            backend="local_cua_driver",
            allow_agent_install=True,
            always_ask_tools=["computer_session_start", "computer_install"],
        )
    )
    assert install_allowed_present == ()

    missing_type_secret = registration_blockers(_make_config(secrets={"crm": "CRM_PASSWORD"}))
    assert [b.code for b in missing_type_secret] == ["TYPE_SECRET_NOT_ALWAYS_ASK"]
    assert "computer_type_secret" in missing_type_secret[0].message

    type_secret_present = registration_blockers(
        _make_config(
            secrets={"crm": "CRM_PASSWORD"},
            always_ask_tools=["computer_session_start", "computer_type_secret"],
        )
    )
    assert type_secret_present == ()

    monkeypatch.setenv("GATEWAY_WORKERS", "2")
    multi_worker = registration_blockers(_make_config())
    assert [b.code for b in multi_worker] == ["MULTI_PROCESS"]


def test_local_driver_refusal_signature_and_matrix(monkeypatch: pytest.MonkeyPatch):
    params = list(inspect.signature(local_driver_refusal).parameters.values())
    assert [p.name for p in params] == ["config"]

    monkeypatch.delenv("DEER_FLOW_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)

    cfg = _make_config()

    refusal = local_driver_refusal(cfg)
    assert refusal is not None and refusal.code == "LOCAL_MULTI_USER"

    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    assert local_driver_refusal(cfg) is None

    monkeypatch.setenv("DEER_FLOW_ENV", "production")
    refusal_prod = local_driver_refusal(cfg)
    assert refusal_prod is not None and refusal_prod.code == "LOCAL_PRODUCTION"

    monkeypatch.delenv("DEER_FLOW_ENV", raising=False)
    monkeypatch.setenv("GATEWAY_WORKERS", "3")
    refusal_workers = local_driver_refusal(cfg)
    assert refusal_workers is not None and refusal_workers.code == "MULTI_PROCESS"

    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    refusal_multi = local_driver_refusal(_make_config(multi_instance=True))
    assert refusal_multi is not None and refusal_multi.code == "MULTI_PROCESS"


def test_auth_disabled_predicates_are_single_source_of_truth(monkeypatch: pytest.MonkeyPatch):
    assert deployment_config.is_auth_disabled is gateway_auth_disabled.is_auth_disabled
    assert deployment_config.is_auth_disabled_requested is gateway_auth_disabled.is_auth_disabled_requested
    assert deployment_config.is_explicit_production_environment is gateway_auth_disabled.is_explicit_production_environment

    cases = [
        (None, None, None, False),
        ("0", None, None, False),
        ("1", None, None, True),
        ("1", "dev", None, True),
        ("1", "prod", None, False),
        ("1", "Production", None, False),
        ("1", None, "production", False),
        ("1", None, " PROD ", False),
    ]
    for auth_val, df_env, env_val, expected in cases:
        for key, value in (("DEER_FLOW_AUTH_DISABLED", auth_val), ("DEER_FLOW_ENV", df_env), ("ENVIRONMENT", env_val)):
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        assert deployment_config.is_auth_disabled() is expected


def test_gateway_worker_count_parsing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    assert gateway_worker_count() == 1

    monkeypatch.setenv("GATEWAY_WORKERS", "   ")
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    assert gateway_worker_count() == 4

    monkeypatch.setenv("GATEWAY_WORKERS", "invalid")
    assert gateway_worker_count() == 4

    monkeypatch.setenv("WEB_CONCURRENCY", "also-invalid")
    assert gateway_worker_count() == 1

    monkeypatch.setenv("GATEWAY_WORKERS", "2")
    monkeypatch.setenv("WEB_CONCURRENCY", "5")
    assert gateway_worker_count() == 2


def test_model_accepts_images_matrix():
    vision_cfg = SimpleNamespace(supports_vision=True)
    text_cfg = SimpleNamespace(supports_vision=False)
    normal_model = SimpleNamespace(_llm_type="openai-chat")
    codex_model = SimpleNamespace(_llm_type="codex-responses")
    bound_codex = SimpleNamespace(bound=SimpleNamespace(bound=codex_model))

    assert llm_type_of(normal_model) == "openai-chat"
    assert llm_type_of(bound_codex) == "codex-responses"
    assert llm_type_of(SimpleNamespace()) is None

    assert model_accepts_images(vision_cfg, normal_model) is True
    assert model_accepts_images(vision_cfg, codex_model) is False
    assert model_accepts_images(vision_cfg, bound_codex) is False
    assert model_accepts_images(text_cfg, normal_model) is False
    assert model_accepts_images(vision_cfg, None) is False
    assert model_accepts_images(None, normal_model) is False
