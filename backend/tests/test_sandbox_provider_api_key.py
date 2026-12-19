"""The bundled sandbox providers normalize ``sandbox.api_key`` before using it.

``boxd`` and ``vefaas`` already resolve their configured keys through
``community.provider_credentials.resolve_api_key``. ``e2b``, ``opensandbox`` and
``tenki`` handed the raw ``sandbox.api_key`` value to a client, which fails in two
ways that the config layer cannot catch:

- ``make config`` copies ``.env.example`` verbatim, so an unconfigured deployment
  carries ``your-e2b-api-key`` as the key. It looks configured to the provider and
  comes back as an opaque SDK authentication failure on the first ``acquire()``
  instead of the provider's own "no api_key configured" path.
- A key read from a file keeps its trailing newline (a Kubernetes Secret created
  with ``kubectl create secret --from-file`` and mounted through ``envFrom``). An
  auth header built from that value is refused by the transport, and the refusal
  quotes the header, key included.

Both are config-normalization bugs, so the fix belongs in the single owner rather
than in each provider. These tests pin the three call sites: a placeholder and a
padded key must read as unconfigured and stripped respectively, and a real key
must still arrive unchanged.

``e2b`` and ``opensandbox`` resolve their single environment variable too. Tenki's
environment path stays with its SDK: ``TENKI_API_KEY`` / ``TENKI_AUTH_TOKEN`` are two
candidates whose precedence the SDK owns, so resolving either here would decide
which credential wins.
"""

from __future__ import annotations

import types
from typing import Any

import pytest

from deerflow.community.e2b_sandbox import e2b_sandbox_provider as e2b_module
from deerflow.community.opensandbox import provider as opensandbox_module
from deerflow.community.tenki import provider as tenki_module
from deerflow.config import SkillsConfig

#: A representative ``.env.example`` placeholder value (the template ships one,
#: for E2B); it stands in for the placeholder shape on all three providers.
PLACEHOLDER = "your-e2b-api-key"
RAW_KEY = "e2b_5f4c2a91"


def _app_config(**sandbox_values: Any) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        sandbox=types.SimpleNamespace(**sandbox_values),
        skills=SkillsConfig(),
    )


def _bare(provider_class: type) -> Any:
    """An instance whose ``_load_config`` runs without provider startup side effects."""
    return object.__new__(provider_class)


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("E2B_API_KEY", "OPEN_SANDBOX_API_KEY", "OPEN_SANDBOX_DOMAIN"):
        monkeypatch.delenv(name, raising=False)


def test_e2b_placeholder_key_reads_as_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(e2b_module, "get_app_config", lambda: _app_config(api_key=PLACEHOLDER))

    assert _bare(e2b_module.E2BSandboxProvider)._load_config()["api_key"] is None


def test_e2b_key_from_env_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(e2b_module, "get_app_config", lambda: _app_config())
    monkeypatch.setenv("E2B_API_KEY", f"{RAW_KEY}\n")

    assert _bare(e2b_module.E2BSandboxProvider)._load_config()["api_key"] == RAW_KEY


def test_e2b_real_key_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(e2b_module, "get_app_config", lambda: _app_config(api_key=RAW_KEY))

    assert _bare(e2b_module.E2BSandboxProvider)._load_config()["api_key"] == RAW_KEY


def test_opensandbox_placeholder_key_reads_as_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opensandbox_module, "get_app_config", lambda: _app_config(api_key=PLACEHOLDER))

    assert _bare(opensandbox_module.OpenSandboxProvider)._load_config()["api_key"] is None


def test_opensandbox_placeholder_key_is_reported_as_unconfigured(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """A placeholder key is not a credential, so the provider warns instead of authenticating."""
    monkeypatch.setattr(opensandbox_module, "get_app_config", lambda: _app_config(api_key=PLACEHOLDER))

    with caplog.at_level("WARNING"):
        _bare(opensandbox_module.OpenSandboxProvider)._load_config()

    assert "no api_key or domain configured" in caplog.text


def test_opensandbox_key_from_env_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The env path is resolved here too, so a padded Secret-mounted key is stripped."""
    monkeypatch.setattr(opensandbox_module, "get_app_config", lambda: _app_config())
    monkeypatch.setenv("OPEN_SANDBOX_API_KEY", f"{RAW_KEY}\n")

    assert _bare(opensandbox_module.OpenSandboxProvider)._load_config()["api_key"] == RAW_KEY


def test_opensandbox_configured_key_wins_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opensandbox_module, "get_app_config", lambda: _app_config(api_key=RAW_KEY))
    monkeypatch.setenv("OPEN_SANDBOX_API_KEY", "env-key")

    assert _bare(opensandbox_module.OpenSandboxProvider)._load_config()["api_key"] == RAW_KEY


def test_opensandbox_padded_env_key_does_not_warn(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(opensandbox_module, "get_app_config", lambda: _app_config())
    monkeypatch.setenv("OPEN_SANDBOX_API_KEY", f"{RAW_KEY}\n")

    with caplog.at_level("WARNING"):
        _bare(opensandbox_module.OpenSandboxProvider)._load_config()

    assert "no api_key or domain configured" not in caplog.text


def test_tenki_placeholder_key_reads_as_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tenki_module, "get_app_config", lambda: _app_config(api_key=PLACEHOLDER))

    assert _bare(tenki_module.TenkiSandboxProvider)._load_config()["api_key"] is None


def test_tenki_key_from_config_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tenki_module, "get_app_config", lambda: _app_config(api_key=f"  {RAW_KEY}  "))

    assert _bare(tenki_module.TenkiSandboxProvider)._load_config()["api_key"] == RAW_KEY
