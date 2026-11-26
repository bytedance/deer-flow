"""Regression tests for provisioner kubeconfig loading and API server TLS settings."""

from __future__ import annotations

import logging

import pytest

_TLS_ENV_VARS = (
    "K8S_API_SERVER",
    "K8S_API_SERVER_INSECURE",
    "K8S_API_SERVER_CA_FILE",
    "K8S_API_SERVER_TLS_SERVER_NAME",
)


def _prepare_api_server_override(
    monkeypatch,
    provisioner_module,
    tmp_path,
    kubeconfig_host="https://127.0.0.1:26443",
    verify_ssl=True,
):
    """Wire a real Configuration as the loaded kubeconfig and clear TLS env vars."""
    kubeconfig_file = tmp_path / "config"
    kubeconfig_file.write_text("apiVersion: v1\n")
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig_file)
    monkeypatch.setattr(provisioner_module.k8s_config, "load_kube_config", lambda **kwargs: None)

    kubeconfig_ca = tmp_path / "kubeconfig-ca.pem"
    kubeconfig_ca.write_text("ca")
    configuration = provisioner_module.k8s_client.Configuration()
    configuration.host = kubeconfig_host
    configuration.verify_ssl = verify_ssl
    configuration.ssl_ca_cert = str(kubeconfig_ca)

    monkeypatch.setattr(
        provisioner_module.k8s_client.Configuration,
        "get_default_copy",
        staticmethod(lambda: configuration),
    )
    monkeypatch.setattr(provisioner_module.k8s_client, "ApiClient", lambda config: ("api-client", config))
    monkeypatch.setattr(provisioner_module.k8s_client, "CoreV1Api", lambda *args, **kwargs: "core-v1")

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    return configuration


def test_wait_for_kubeconfig_rejects_directory(tmp_path, provisioner_module):
    """Directory mount at kubeconfig path should fail fast with clear error."""
    kubeconfig_dir = tmp_path / "config_dir"
    kubeconfig_dir.mkdir()

    provisioner_module.KUBECONFIG_PATH = str(kubeconfig_dir)

    try:
        provisioner_module._wait_for_kubeconfig(timeout=1)
        raise AssertionError("Expected RuntimeError for directory kubeconfig path")
    except RuntimeError as exc:
        assert "directory" in str(exc)


def test_wait_for_kubeconfig_accepts_file(tmp_path, provisioner_module):
    """Regular file mount should pass readiness wait."""
    kubeconfig_file = tmp_path / "config"
    kubeconfig_file.write_text("apiVersion: v1\n")

    provisioner_module.KUBECONFIG_PATH = str(kubeconfig_file)

    # Should return immediately without raising.
    provisioner_module._wait_for_kubeconfig(timeout=1)


def test_init_k8s_client_rejects_directory_path(tmp_path, provisioner_module):
    """KUBECONFIG_PATH that resolves to a directory should be rejected."""
    kubeconfig_dir = tmp_path / "config_dir"
    kubeconfig_dir.mkdir()

    provisioner_module.KUBECONFIG_PATH = str(kubeconfig_dir)

    try:
        provisioner_module._init_k8s_client()
        raise AssertionError("Expected RuntimeError for directory kubeconfig path")
    except RuntimeError as exc:
        assert "expected a file" in str(exc)


def test_init_k8s_client_uses_file_kubeconfig(tmp_path, monkeypatch, provisioner_module):
    """When file exists, provisioner should load kubeconfig file path."""
    kubeconfig_file = tmp_path / "config"
    kubeconfig_file.write_text("apiVersion: v1\n")

    called: dict[str, object] = {}

    def fake_load_kube_config(config_file: str):
        called["config_file"] = config_file

    monkeypatch.setattr(
        provisioner_module.k8s_config,
        "load_kube_config",
        fake_load_kube_config,
    )
    monkeypatch.setattr(
        provisioner_module.k8s_client,
        "CoreV1Api",
        lambda *args, **kwargs: "core-v1",
    )

    provisioner_module.KUBECONFIG_PATH = str(kubeconfig_file)

    result = provisioner_module._init_k8s_client()

    assert called["config_file"] == str(kubeconfig_file)
    assert result == "core-v1"


def test_init_k8s_client_falls_back_to_incluster_when_missing(tmp_path, monkeypatch, provisioner_module):
    """When kubeconfig file is missing, in-cluster config should be attempted."""
    missing_path = tmp_path / "missing-config"

    calls: dict[str, int] = {"incluster": 0}

    def fake_load_incluster_config():
        calls["incluster"] += 1

    monkeypatch.setattr(
        provisioner_module.k8s_config,
        "load_incluster_config",
        fake_load_incluster_config,
    )
    monkeypatch.setattr(
        provisioner_module.k8s_client,
        "CoreV1Api",
        lambda *args, **kwargs: "core-v1",
    )

    provisioner_module.KUBECONFIG_PATH = str(missing_path)

    result = provisioner_module._init_k8s_client()

    assert calls["incluster"] == 1
    assert result == "core-v1"


def test_k8s_api_server_keeps_verification_and_matches_certificate_name(tmp_path, monkeypatch, provisioner_module):
    """Rewriting the host must not disable TLS verification or break the cert match."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    assert provisioner_module._init_k8s_client() == "core-v1"

    assert configuration.host == "https://host.docker.internal:26443"
    assert configuration.verify_ssl is True
    # The certificate is issued for the kubeconfig address, not the rewritten host.
    assert configuration.assert_hostname == "127.0.0.1"
    assert configuration.tls_server_name == "127.0.0.1"
    # The kubeconfig CA is reused rather than dropped.
    assert configuration.ssl_ca_cert == str(tmp_path / "kubeconfig-ca.pem")


def test_k8s_api_server_ca_file_override(tmp_path, monkeypatch, provisioner_module):
    """An explicit CA file should replace the CA carried by the kubeconfig."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("ca")

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(ca_file))

    provisioner_module._init_k8s_client()

    assert configuration.ssl_ca_cert == str(ca_file)
    assert configuration.verify_ssl is True


def test_k8s_api_server_rejects_missing_ca_file(tmp_path, monkeypatch, provisioner_module):
    """A CA path that is not mounted should fail at startup, not on the first request."""
    _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(tmp_path / "missing-ca.pem"))

    with pytest.raises(RuntimeError, match="CA_FILE"):
        provisioner_module._init_k8s_client()


def test_k8s_api_server_tls_server_name_override(tmp_path, monkeypatch, provisioner_module):
    """An explicit server name wins over the address derived from the kubeconfig."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_TLS_SERVER_NAME", "k8s.internal")

    provisioner_module._init_k8s_client()

    assert configuration.assert_hostname == "k8s.internal"
    assert configuration.tls_server_name == "k8s.internal"


def test_k8s_api_server_insecure_opt_in_disables_verification(tmp_path, monkeypatch, provisioner_module, caplog):
    """Verification is only disabled when the operator explicitly opts in, and it warns."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_INSECURE", "1")

    with caplog.at_level(logging.WARNING):
        provisioner_module._init_k8s_client()

    assert configuration.verify_ssl is False
    assert configuration.host == "https://host.docker.internal:26443"
    assert "K8S_API_SERVER_INSECURE" in caplog.text


def test_k8s_api_server_insecure_allows_cleartext_scheme(tmp_path, monkeypatch, provisioner_module):
    """The opt-in is the only way to use a non-https address."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "http://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_INSECURE", "true")

    provisioner_module._init_k8s_client()

    assert configuration.host == "http://host.docker.internal:26443"
    assert configuration.verify_ssl is False


def test_k8s_api_server_rejects_cleartext_scheme(tmp_path, monkeypatch, provisioner_module):
    """A non-https API server would leak the credential, so reject it by default."""
    _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "http://host.docker.internal:26443")

    with pytest.raises(RuntimeError, match="https"):
        provisioner_module._init_k8s_client()


def test_k8s_api_server_rejects_missing_host(tmp_path, monkeypatch, provisioner_module):
    """A scheme without a host is not a usable API server address."""
    _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://")

    with pytest.raises(RuntimeError, match="include a host"):
        provisioner_module._init_k8s_client()


def test_k8s_api_server_reenables_verification_for_insecure_kubeconfig(tmp_path, monkeypatch, provisioner_module, caplog):
    """An override moves traffic to a new hop, so do not inherit a disabled check."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path, verify_ssl=False)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    with caplog.at_level(logging.WARNING):
        provisioner_module._init_k8s_client()

    assert configuration.verify_ssl is True
    assert "K8S_API_SERVER_INSECURE" in caplog.text


def test_k8s_api_server_same_host_different_port_keeps_hostname_check(tmp_path, monkeypatch, provisioner_module):
    """Rewriting only the port should leave the certificate name as the same host."""
    configuration = _prepare_api_server_override(
        monkeypatch,
        provisioner_module,
        tmp_path,
        kubeconfig_host="https://host.docker.internal:6443",
    )

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    provisioner_module._init_k8s_client()

    assert configuration.assert_hostname is None
    assert configuration.verify_ssl is True


def test_k8s_api_server_does_not_derive_an_unspecified_address(tmp_path, monkeypatch, provisioner_module, caplog):
    """0.0.0.0 can never appear in a certificate, so ask for the real name instead."""
    configuration = _prepare_api_server_override(
        monkeypatch,
        provisioner_module,
        tmp_path,
        kubeconfig_host="https://0.0.0.0:26443",
    )

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    with caplog.at_level(logging.WARNING):
        provisioner_module._init_k8s_client()

    assert configuration.assert_hostname is None
    assert configuration.verify_ssl is True
    assert "K8S_API_SERVER_TLS_SERVER_NAME" in caplog.text


def test_k8s_api_server_respects_kubeconfig_tls_server_name(tmp_path, monkeypatch, provisioner_module):
    """A tls-server-name already set in the kubeconfig must not be overwritten."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)
    configuration.tls_server_name = "kubeconfig-name"

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    provisioner_module._init_k8s_client()

    assert configuration.tls_server_name == "kubeconfig-name"
    assert configuration.assert_hostname == "kubeconfig-name"


def test_k8s_api_server_override_survives_token_refresh(tmp_path, monkeypatch, provisioner_module):
    """Token kubeconfigs re-apply their settings on every request; ours must win."""
    kubeconfig_file = tmp_path / "config"
    kubeconfig_file.write_text(
        "apiVersion: v1\n"
        "kind: Config\n"
        "clusters:\n"
        "- name: c\n"
        "  cluster:\n"
        "    server: https://127.0.0.1:26443\n"
        "users:\n"
        "- name: u\n"
        "  user:\n"
        "    token: test-token\n"
        "contexts:\n"
        "- name: ctx\n"
        "  context:\n"
        "    cluster: c\n"
        "    user: u\n"
        "current-context: ctx\n"
    )
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig_file)

    captured: dict[str, object] = {}

    def fake_core_v1(api_client):
        captured["configuration"] = api_client[1]
        return "core-v1"

    monkeypatch.setattr(provisioner_module.k8s_client, "ApiClient", lambda config: ("api-client", config))
    monkeypatch.setattr(provisioner_module.k8s_client, "CoreV1Api", fake_core_v1)
    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        assert provisioner_module._init_k8s_client() == "core-v1"
        configuration = captured["configuration"]
        # Requests trigger the kubeconfig's refresh hook before building the URL.
        configuration.get_api_key_with_prefix("authorization")
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)

    assert configuration.host == "https://host.docker.internal:26443"
    assert configuration.assert_hostname == "127.0.0.1"
    assert configuration.verify_ssl is True


def test_k8s_api_server_absent_keeps_default_client(tmp_path, monkeypatch, provisioner_module):
    """Without the override the provisioner should use the loaded kubeconfig client."""
    _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    def fail():
        raise AssertionError("get_default_copy must not run without K8S_API_SERVER")

    monkeypatch.setattr(provisioner_module.k8s_client.Configuration, "get_default_copy", staticmethod(fail))

    assert provisioner_module._init_k8s_client() == "core-v1"
