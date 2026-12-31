"""Tests for Computer Use configuration schema and defaults."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr, ValidationError

from deerflow.config.app_config import AppConfig
from deerflow.config.computer_use_config import (
    ComputerLeaseConfig,
    ComputerLocalAppGrant,
    ComputerObservationConfig,
    ComputerRemoteConfig,
    ComputerStreamConfig,
    ComputerUseConfig,
    get_computer_use_config,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_computer_use_defaults_disabled():
    cfg = ComputerUseConfig()
    assert cfg.enabled is False
    assert cfg.backend == "remote_cua"
    assert cfg.idle_timeout_seconds == 900
    assert cfg.lease.default_ttl_minutes == 15
    assert cfg.lease.max_ttl_minutes == 60
    assert cfg.observation.max_frames == 2
    assert cfg.observation.max_text_chars == 12000
    assert cfg.observation.max_elements == 250
    assert cfg.observation.max_image_dimension == 1280
    assert cfg.stream.enabled is True
    assert cfg.stream.frame_interval_ms == 1000
    assert cfg.stream.max_image_dimension == 1280
    assert cfg.remote.base_url is None
    assert cfg.remote.token is None
    assert cfg.remote.timeout_seconds == 30
    assert cfg.remote.allow_insecure_http is False
    assert cfg.local_driver.allow_agent_install is False
    assert cfg.local_driver.apps == []
    assert cfg.secrets == {}


def test_computer_use_rejects_unknown_keys():
    with pytest.raises(ValidationError):
        ComputerUseConfig(unknown_key=True)
    with pytest.raises(ValidationError):
        ComputerLeaseConfig(extra_field=1)
    with pytest.raises(ValidationError):
        ComputerRemoteConfig(api_key="nope")


def test_remote_base_url_validation():
    cfg = ComputerRemoteConfig(base_url="  https://desktop.internal:3211/  ", token=SecretStr("secret-tok"))
    assert cfg.base_url == "https://desktop.internal:3211"
    assert isinstance(cfg.token, SecretStr)
    assert "secret-tok" not in repr(cfg)

    invalid_urls = [
        "ftp://desktop.internal:3211",
        "https://user:pass@desktop.internal:3211",
        "https://user@desktop.internal:3211",
        "https://@desktop.internal:3211",
        "https://:@desktop.internal:3211",
        "https://:secret@desktop.internal:3211",
        "https://desktop.internal:3211?x=1",
        "https://desktop.internal:3211#frag",
        "https://desktop internal:3211",
        "https://",
        "http://desktop.internal:notaport",
        "https://desktop.internal:0",
        "https://desktop.internal:65536",
        "desktop.internal:3211",
    ]
    for bad_url in invalid_urls:
        with pytest.raises(ValidationError, match="computer_use.remote.base_url must be an HTTP\\(S\\) base URL without credentials, query or fragment"):
            ComputerRemoteConfig(base_url=bad_url)


@pytest.mark.parametrize("bad_token", ["mysecret\r\nX-Injected: 1", "mysecret\nnext", "mysecret\rnext"])
def test_remote_token_rejects_crlf(bad_token):
    with pytest.raises(ValidationError, match="CR or LF") as exc_info:
        ComputerRemoteConfig(token=SecretStr(bad_token))
    assert "X-Injected" not in str(exc_info.value)
    assert "mysecret" not in str(exc_info.value)


def test_lease_default_ttl_cannot_exceed_max_ttl():
    with pytest.raises(ValidationError, match="computer_use.lease.default_ttl_minutes must not exceed max_ttl_minutes"):
        ComputerLeaseConfig(default_ttl_minutes=30, max_ttl_minutes=15)

    valid = ComputerLeaseConfig(default_ttl_minutes=15, max_ttl_minutes=15)
    assert valid.default_ttl_minutes == 15
    assert valid.max_ttl_minutes == 15


def test_local_app_grant_requires_exactly_one_and_absolute_executable():
    assert ComputerLocalAppGrant(bundle_id="com.apple.TextEdit").bundle_id == "com.apple.TextEdit"
    assert ComputerLocalAppGrant(executable="/usr/bin/gnome-calculator").executable == "/usr/bin/gnome-calculator"
    assert ComputerLocalAppGrant(executable="C:\\Program Files\\App\\app.exe").executable == "C:\\Program Files\\App\\app.exe"

    with pytest.raises(ValidationError):
        ComputerLocalAppGrant()
    with pytest.raises(ValidationError):
        ComputerLocalAppGrant(bundle_id="   ", executable=None)
    with pytest.raises(ValidationError):
        ComputerLocalAppGrant(bundle_id="com.apple.TextEdit", executable="/usr/bin/app")
    with pytest.raises(ValidationError):
        ComputerLocalAppGrant(executable="relative/app")


def test_numeric_fields_reject_booleans():
    with pytest.raises(ValidationError):
        ComputerLeaseConfig(default_ttl_minutes=True)
    with pytest.raises(ValidationError):
        ComputerLeaseConfig(max_ttl_minutes=False)
    with pytest.raises(ValidationError):
        ComputerObservationConfig(max_frames=True)
    with pytest.raises(ValidationError):
        ComputerObservationConfig(max_text_chars=True)
    with pytest.raises(ValidationError):
        ComputerObservationConfig(max_elements=True)
    with pytest.raises(ValidationError):
        ComputerObservationConfig(max_image_dimension=True)
    with pytest.raises(ValidationError):
        ComputerStreamConfig(frame_interval_ms=True)
    with pytest.raises(ValidationError):
        ComputerStreamConfig(max_image_dimension=True)
    with pytest.raises(ValidationError):
        ComputerRemoteConfig(timeout_seconds=True)
    with pytest.raises(ValidationError):
        ComputerUseConfig(idle_timeout_seconds=True)


def test_secrets_map_reference_names_to_environment_variable_names():
    cfg = ComputerUseConfig(secrets={"crm_password": "CRM_DESKTOP_PASSWORD", "vpn.otp-seed": "_VPN_SEED"})
    assert cfg.secrets == {"crm_password": "CRM_DESKTOP_PASSWORD", "vpn.otp-seed": "_VPN_SEED"}
    assert ComputerUseConfig(secrets=None).secrets == {}

    for bad_ref in ["", "-leading-dash", "has space", "x" * 65, "semi;colon"]:
        with pytest.raises(ValidationError, match="reference names must be"):
            ComputerUseConfig(secrets={bad_ref: "SOME_VAR"})

    with pytest.raises(ValidationError, match="at most 32"):
        ComputerUseConfig(secrets={f"ref{i}": "SOME_VAR" for i in range(33)})
    with pytest.raises(ValidationError, match="must be a mapping"):
        ComputerUseConfig(secrets=["CRM_DESKTOP_PASSWORD"])


@pytest.mark.parametrize("bad_env_name", ["$CRM_DESKTOP_PASSWORD", "plain-secret-value!", "9STARTS_WITH_DIGIT", "", "has space"])
def test_secrets_reject_non_names_without_echoing_the_value(bad_env_name: str):
    with pytest.raises(ValidationError, match=r"computer_use\.secrets\.crm must be a bare environment variable name") as exc_info:
        ComputerUseConfig(secrets={"crm": bad_env_name})
    if bad_env_name:
        assert bad_env_name not in str(exc_info.value)


def test_secrets_written_as_dollar_reference_fail_to_load_without_leaking_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # AppConfig substitutes ``$NAME`` at load time, so the validator sees the plaintext.
    monkeypatch.setenv("CRM_DESKTOP_PASSWORD", "pa55word-with/symbols!")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "sandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\ncomputer_use:\n  secrets:\n    crm: $CRM_DESKTOP_PASSWORD\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(ValidationError) as exc_info:
        AppConfig.from_file(str(config_path))
    assert "pa55word-with/symbols!" not in str(exc_info.value)
    assert "computer_use.secrets.crm must be a bare environment variable name" in str(exc_info.value)


def test_example_config_keeps_computer_use_disabled():
    cfg = AppConfig.from_file(str(REPO_ROOT / "config.example.yaml"))
    assert cfg.computer_use.enabled is False


def test_get_computer_use_config_guards_mocks_and_disabled():
    assert get_computer_use_config(MagicMock()) is None
    assert get_computer_use_config(SimpleNamespace()) is None
    assert get_computer_use_config(SimpleNamespace(computer_use=ComputerUseConfig(enabled=False))) is None
    enabled_cfg = ComputerUseConfig(enabled=True)
    assert get_computer_use_config(SimpleNamespace(computer_use=enabled_cfg)) is enabled_cfg
