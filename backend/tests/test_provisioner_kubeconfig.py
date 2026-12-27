"""Regression tests for provisioner kubeconfig loading and API server TLS settings."""

from __future__ import annotations

import base64
import contextlib
import datetime
import ipaddress
import locale
import logging
import pathlib
import socket
import ssl
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
import urllib3
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

_TLS_ENV_VARS = (
    "K8S_API_SERVER",
    "K8S_API_SERVER_INSECURE",
    "K8S_API_SERVER_CA_FILE",
    "K8S_API_SERVER_TLS_SERVER_NAME",
)

_PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


@pytest.fixture(autouse=True)
def _clear_ambient_environment(monkeypatch):
    """Keep every case independent of variables set on the runner.

    ``Configuration.__init__`` copies the proxy variables into the client, so a
    runner-wide proxy without a loopback bypass sends the handshake to the proxy
    and fails with ``ProxyError`` before it reaches the local test server.  The
    ``K8S_API_SERVER`` variables select the address-override branch, so a runner
    that sets them makes the plain-kubeconfig cases take that branch instead.
    """
    for name in _PROXY_ENV_VARS + _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _prepare_api_server_override(
    monkeypatch,
    provisioner_module,
    tmp_path,
    kubeconfig_host="https://127.0.0.1:26443",
    verify_ssl=True,
):
    """Load a kubeconfig-shaped Configuration and clear the TLS env vars.

    The real ``ApiClient`` and ``CoreV1Api`` stay in place, so assertions can read
    what the SDK actually applied to its connection pool.
    """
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

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    return configuration


def _pool_kwargs(core_v1):
    """Read the TLS settings the SDK applied to its urllib3 connection pool."""
    return core_v1.api_client.rest_client.pool_manager.connection_pool_kw


def _write_token_kubeconfig(path, server="https://127.0.0.1:26443"):
    """Write a kubeconfig whose bearer token installs a credential refresh hook."""
    path.write_text(
        f"apiVersion: v1\nkind: Config\nclusters:\n- name: c\n  cluster:\n    server: {server}\nusers:\n- name: u\n  user:\n    token: test-token\ncontexts:\n- name: ctx\n  context:\n    cluster: c\n    user: u\ncurrent-context: ctx\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _self_signed_pair(tmp_path, san_ip="127.0.0.1", name="server", san_dns=None):
    """Write a self-signed certificate/key pair.

    The certificate always carries the ``san_ip`` IP address, plus ``san_dns``
    when given.  A certificate with no IP SAN cannot be matched against an IP
    address at all, so the address is the baseline every case starts from.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "provisioner-test")])
    now = datetime.datetime.now(datetime.UTC)
    names = [x509.IPAddress(ipaddress.ip_address(san_ip))]
    names.extend(x509.DNSName(value) for value in san_dns or ())
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / f"{name}.crt"
    key_path = tmp_path / f"{name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _write_rotating_exec_kubeconfig(tmp_path, server="https://127.0.0.1:26443"):
    """Write a kubeconfig whose exec plugin issues a new, already-expired token.

    An expiry in the past makes the loader refresh on every request, so the test
    observes real credential rotation rather than a replayed static token.  Each
    run records its token in a file of its own, because concurrent appends to one
    shared file lose lines on Windows.
    """
    invocations = tmp_path / "exec-invocations"
    invocations.mkdir()
    plugin = tmp_path / "rotate_token.py"
    plugin.write_text(
        "import json, pathlib, time, uuid\n"
        f"directory = pathlib.Path({str(invocations)!r})\n"
        "token = 'rotated-' + uuid.uuid4().hex\n"
        "# The name sorts in invocation order; the token itself is random.\n"
        "(directory / ('%020d-%s' % (time.time_ns(), token))).write_text(token, encoding='utf-8')\n"
        "print(json.dumps({'apiVersion': 'client.authentication.k8s.io/v1beta1',\n"
        "                  'kind': 'ExecCredential',\n"
        "                  'status': {'token': token,\n"
        "                             'expirationTimestamp': '2020-01-01T00:00:00Z'}}))\n",
        encoding="utf-8",
        newline="\n",
    )
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text(
        "apiVersion: v1\n"
        "kind: Config\n"
        "clusters:\n"
        "- name: c\n"
        "  cluster:\n"
        f"    server: {server}\n"
        "users:\n"
        "- name: u\n"
        "  user:\n"
        "    exec:\n"
        "      apiVersion: client.authentication.k8s.io/v1beta1\n"
        f"      command: {sys.executable}\n"
        "      args:\n"
        "      - -I\n"
        f"      - {plugin}\n"
        "contexts:\n"
        "- name: ctx\n"
        "  context:\n"
        "    cluster: c\n"
        "    user: u\n"
        "current-context: ctx\n",
        encoding="utf-8",
        newline="\n",
    )
    return kubeconfig


class _ApiResourceHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"kind":"APIResourceList","groupVersion":"v1","resources":[]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _TLSApiServer(HTTPServer):
    def __init__(self, host, handler):
        # TCPServer opens its socket in __init__, so the family must be set first.
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, 0), handler, bind_and_activate=False)


@contextlib.contextmanager
def _tls_api_server(cert_path, key_path, host="127.0.0.1"):
    """Serve the API resource list over TLS on a loopback port."""
    server = _TLSApiServer(host, _ApiResourceHandler)
    try:
        server.server_bind()
        server.server_activate()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert_path), str(key_path))
        server.socket = context.wrap_socket(server.socket, server_side=True)
    except BaseException:
        server.server_close()
        raise
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def _no_retries(monkeypatch, provisioner_module):
    """Stop urllib3 retrying, so a rejected handshake surfaces on the first try.

    The pool takes its retry setting from the configuration when the client is
    constructed, so this has to be in place before ``_init_k8s_client`` runs.
    """
    configuration_type = provisioner_module.k8s_client.Configuration
    original = configuration_type.get_default_copy

    def copy_without_retries(cls):
        configuration = original()
        configuration.retries = 0
        return configuration

    monkeypatch.setattr(configuration_type, "get_default_copy", classmethod(copy_without_retries))


def _client_cannot_verify_ip_sans() -> bool:
    """True when this Python exposes no IP SAN to a client-side hostname match.

    urllib3 matches the hostname against ``getpeercert()``, so a build that drops
    IP addresses from that mapping cannot exercise the IP-SAN cases end to end.
    """
    with tempfile.TemporaryDirectory() as directory:
        cert_path, key_path = _self_signed_pair(pathlib.Path(directory))
        with _tls_api_server(cert_path, key_path) as server:
            context = ssl.create_default_context(cafile=str(cert_path))
            context.check_hostname = False
            with socket.create_connection(("127.0.0.1", server.server_port), timeout=10) as raw:
                with context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                    return not tls.getpeercert().get("subjectAltName")


_skip_ip_san_match = pytest.mark.skipif(
    _client_cannot_verify_ip_sans(),
    reason="this Python returns no peer certificate for a certificate with only IP SANs",
)


def _ipv6_loopback_available() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return False
    return True


_skip_no_ipv6 = pytest.mark.skipif(not _ipv6_loopback_available(), reason="no IPv6 loopback on this host")

_skip_without_utf8_locale = pytest.mark.skipif(
    locale.getpreferredencoding(False).lower().replace("-", "") != "utf8",
    reason=("the Kubernetes client reads a kubeconfig with the locale encoding, so it misreads a non-ASCII host outside UTF-8 mode"),
)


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("explicit", "has_token", "mount_at", "expected_wait"),
    [
        pytest.param(False, True, None, 0, id="in-cluster"),
        pytest.param(False, True, 0, 0, id="existing-file"),
        pytest.param(True, True, 4, 4, id="explicit-delayed-mount"),
        pytest.param(False, False, 4, 4, id="missing-token"),
        pytest.param(True, True, None, 30, id="explicit-timeout-fallback"),
    ],
)
async def test_startup_kubeconfig_priority(tmp_path, monkeypatch, provisioner_module, explicit, has_token, mount_at, expected_wait):
    from kubernetes.config import incluster_config

    config = tmp_path / "config"
    provisioner_module.KUBECONFIG_PATH = str(config)
    if explicit:
        monkeypatch.setenv("KUBECONFIG_PATH", str(config))
    else:
        monkeypatch.delenv("KUBECONFIG_PATH", raising=False)

    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
    token = tmp_path / "token"
    if has_token:
        token.write_text("test-token")
    ca = tmp_path / "ca.crt"
    ca.write_text("test-ca")
    monkeypatch.setattr(incluster_config, "SERVICE_TOKEN_FILENAME", str(token))
    monkeypatch.setattr(incluster_config, "SERVICE_CERT_FILENAME", str(ca))

    elapsed = 0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        if elapsed == mount_at:
            _write_token_kubeconfig(config)

    advance(0)
    monkeypatch.setattr(provisioner_module, "time", SimpleNamespace(time=lambda: elapsed, sleep=advance))
    monkeypatch.setattr(provisioner_module, "_ensure_namespace", lambda: None)
    monkeypatch.setattr(provisioner_module, "_sweep_orphaned_pods", lambda **kwargs: None)
    configuration = provisioner_module.k8s_client.Configuration
    original_default = configuration._default
    try:
        async with provisioner_module.lifespan(provisioner_module.app):
            assert elapsed == expected_wait
            expected_host = "https://10.0.0.1:443" if mount_at is None else "https://127.0.0.1:26443"
            assert provisioner_module.core_v1.api_client.configuration.host == expected_host
    finally:
        configuration.set_default(original_default)


def test_k8s_api_server_keeps_verification_and_matches_certificate_name(tmp_path, monkeypatch, provisioner_module):
    """Rewriting the host must not disable TLS verification or break the cert match."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    core_v1 = provisioner_module._init_k8s_client()

    assert configuration.host == "https://host.docker.internal:26443"
    assert configuration.verify_ssl is True
    # The certificate is issued for the kubeconfig address, not the rewritten host.
    assert configuration.assert_hostname == "127.0.0.1"
    assert configuration.tls_server_name == "127.0.0.1"
    # The kubeconfig CA is reused rather than dropped.
    assert configuration.ssl_ca_cert == str(tmp_path / "kubeconfig-ca.pem")

    # The SDK must carry those settings into the pool it actually dials with.
    pool = _pool_kwargs(core_v1)
    assert pool["cert_reqs"] == ssl.CERT_REQUIRED
    assert pool["assert_hostname"] == "127.0.0.1"
    assert pool["server_hostname"] == "127.0.0.1"
    assert pool["ca_certs"] == str(tmp_path / "kubeconfig-ca.pem")


def test_k8s_api_server_ca_file_override(tmp_path, monkeypatch, provisioner_module):
    """An explicit CA file should replace the CA carried by the kubeconfig."""
    kubeconfig_ca = tmp_path / "kubeconfig-ca.pem"
    kubeconfig_ca.write_text("kubeconfig-ca", encoding="utf-8")
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text(
        "apiVersion: v1\n"
        "kind: Config\n"
        "clusters:\n"
        "- name: c\n"
        "  cluster:\n"
        "    server: https://127.0.0.1:26443\n"
        f"    certificate-authority: {kubeconfig_ca.as_posix()}\n"
        "users:\n"
        "- name: u\n"
        "  user:\n"
        "    token: test-token\n"
        "contexts:\n"
        "- name: ctx\n"
        "  context:\n"
        "    cluster: c\n"
        "    user: u\n"
        "current-context: ctx\n",
        encoding="utf-8",
        newline="\n",
    )
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("ca", encoding="utf-8")

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(ca_file))

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        core_v1 = provisioner_module._init_k8s_client()
        configuration = core_v1.api_client.configuration
        assert configuration.ssl_ca_cert == str(ca_file)
        assert configuration.verify_ssl is True
        assert _pool_kwargs(core_v1)["ca_certs"] == str(ca_file)
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


def test_k8s_api_server_ca_file_accepts_a_relative_path(tmp_path, monkeypatch, provisioner_module):
    """A relative CA path must resolve the same way for the check and the loader.

    The startup check resolves against the working directory, while the loader
    resolves ``certificate-authority`` against the kubeconfig's directory, so a
    relative value must be made absolute before it reaches the loader.
    """
    certs = tmp_path / "certs"
    certs.mkdir()
    ca_file = certs / "ca.pem"
    ca_file.write_text("ca", encoding="utf-8")
    kubeconfig_dir = tmp_path / "kube"
    kubeconfig_dir.mkdir()
    kubeconfig = kubeconfig_dir / "config"
    kubeconfig.write_text(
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
        "current-context: ctx\n",
        encoding="utf-8",
        newline="\n",
    )
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)
    kubeconfig_bytes = kubeconfig.read_bytes()

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", "certs/ca.pem")

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        core_v1 = provisioner_module._init_k8s_client()
        configuration = core_v1.api_client.configuration
        assert configuration.ssl_ca_cert == str(ca_file)
        assert configuration.host == "https://host.docker.internal:26443"
        assert configuration.verify_ssl is True
        assert _pool_kwargs(core_v1)["ca_certs"] == str(ca_file)
        assert kubeconfig.read_bytes() == kubeconfig_bytes
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


def test_k8s_api_server_rejects_missing_ca_file(tmp_path, monkeypatch, provisioner_module):
    """A CA path that is not mounted should fail at startup, not on the first request."""
    _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(tmp_path / "missing-ca.pem"))

    with pytest.raises(RuntimeError, match="CA_FILE"):
        provisioner_module._init_k8s_client()


def test_k8s_api_server_ignores_an_unused_ca_file(tmp_path, monkeypatch, provisioner_module):
    """Without an address override the CA variable has no effect, so it cannot fail startup."""
    _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.delenv("K8S_API_SERVER", raising=False)
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(tmp_path / "missing-ca.pem"))

    provisioner_module._init_k8s_client()


def test_k8s_api_server_rejects_an_unparseable_server_name(tmp_path, monkeypatch, provisioner_module):
    """A name the client cannot parse fails with the variable that supplied it."""
    _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_TLS_SERVER_NAME", "my cluster")

    with pytest.raises(RuntimeError, match="K8S_API_SERVER_TLS_SERVER_NAME"):
        provisioner_module._init_k8s_client()


def test_k8s_api_server_rejects_an_unparseable_kubeconfig_server_name(tmp_path, monkeypatch, provisioner_module):
    """The same check covers a tls-server-name taken from the kubeconfig."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)
    configuration.tls_server_name = "my cluster"

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    with pytest.raises(RuntimeError, match="kubeconfig tls-server-name"):
        provisioner_module._init_k8s_client()


def test_k8s_api_server_insecure_tolerates_a_missing_ca_file(tmp_path, monkeypatch, provisioner_module, caplog):
    """Verification is off, so a missing bundle must not fail startup."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(tmp_path / "missing-ca.pem"))
    monkeypatch.setenv("K8S_API_SERVER_INSECURE", "1")

    with caplog.at_level(logging.WARNING):
        provisioner_module._init_k8s_client()

    assert configuration.verify_ssl is False
    assert "K8S_API_SERVER_CA_FILE" in caplog.text


def test_k8s_api_server_tls_server_name_override(tmp_path, monkeypatch, provisioner_module):
    """An explicit server name wins over the address derived from the kubeconfig."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_TLS_SERVER_NAME", "k8s.internal")

    core_v1 = provisioner_module._init_k8s_client()

    assert configuration.assert_hostname == "k8s.internal"
    assert configuration.tls_server_name == "k8s.internal"
    assert _pool_kwargs(core_v1)["assert_hostname"] == "k8s.internal"


def test_k8s_api_server_insecure_opt_in_disables_verification(tmp_path, monkeypatch, provisioner_module, caplog):
    """Verification is only disabled when the operator explicitly opts in, and it warns."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_INSECURE", "1")

    with caplog.at_level(logging.WARNING):
        core_v1 = provisioner_module._init_k8s_client()

    assert configuration.verify_ssl is False
    assert configuration.host == "https://host.docker.internal:26443"
    assert "K8S_API_SERVER_INSECURE" in caplog.text
    assert _pool_kwargs(core_v1)["cert_reqs"] == ssl.CERT_NONE


def test_k8s_api_server_insecure_still_requires_https(tmp_path, monkeypatch, provisioner_module):
    """Disabling verification is not a licence to send the credential in cleartext."""
    _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "http://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_INSECURE", "true")

    with pytest.raises(RuntimeError, match="https"):
        provisioner_module._init_k8s_client()


def test_k8s_api_server_insecure_rejects_a_non_http_scheme(tmp_path, monkeypatch, provisioner_module):
    """The opt-in must not open the door to schemes the client cannot serve safely."""
    _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "ftp://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_INSECURE", "1")

    with pytest.raises(RuntimeError, match="https"):
        provisioner_module._init_k8s_client()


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
        core_v1 = provisioner_module._init_k8s_client()

    assert configuration.verify_ssl is True
    assert "K8S_API_SERVER_INSECURE" in caplog.text
    assert _pool_kwargs(core_v1)["cert_reqs"] == ssl.CERT_REQUIRED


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


@_skip_ip_san_match
def test_k8s_api_server_matches_a_certificate_listing_the_wildcard_address(tmp_path, monkeypatch, provisioner_module):
    """A privately issued certificate can list 0.0.0.0 as an IP SAN, so keep it."""
    cert_path, key_path = _self_signed_pair(tmp_path, san_ip="0.0.0.0")
    kubeconfig = _write_token_kubeconfig(tmp_path / "config", server="https://0.0.0.0:26443")
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        with _tls_api_server(cert_path, key_path) as server:
            monkeypatch.setenv("K8S_API_SERVER", f"https://localhost:{server.server_port}")
            monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(cert_path))
            core_v1 = provisioner_module._init_k8s_client()
            assert core_v1.api_client.configuration.assert_hostname == "0.0.0.0"
            assert core_v1.get_api_resources().kind == "APIResourceList"
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


@_skip_no_ipv6
@_skip_ip_san_match
def test_k8s_api_server_matches_a_certificate_listing_the_ipv6_wildcard_address(tmp_path, monkeypatch, provisioner_module):
    """The IPv6 unspecified address follows the same path and must match too."""
    cert_path, key_path = _self_signed_pair(tmp_path, san_ip="::")
    kubeconfig = _write_token_kubeconfig(tmp_path / "config", server="https://[::]:26443")
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        with _tls_api_server(cert_path, key_path, host="::1") as server:
            monkeypatch.setenv("K8S_API_SERVER", f"https://[::1]:{server.server_port}")
            monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(cert_path))
            core_v1 = provisioner_module._init_k8s_client()
            assert core_v1.api_client.configuration.assert_hostname == "::"
            assert core_v1.get_api_resources().kind == "APIResourceList"
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


def test_k8s_api_server_wildcard_address_with_dns_only_certificate_is_diagnosable(tmp_path, monkeypatch, provisioner_module, caplog):
    """A certificate that omits 0.0.0.0 cannot match it; the operator must be told what to set."""
    cert_path, key_path = _self_signed_pair(tmp_path, san_dns=["localhost", "host.docker.internal"])
    kubeconfig = _write_token_kubeconfig(tmp_path / "config", server="https://0.0.0.0:26443")
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        with _tls_api_server(cert_path, key_path) as server:
            # A scoped context, not monkeypatch.undo(): undo() also reverts the
            # patches autouse fixtures made with the same monkeypatch.
            with monkeypatch.context() as scoped:
                scoped.setenv("K8S_API_SERVER", f"https://localhost:{server.server_port}")
                scoped.setenv("K8S_API_SERVER_CA_FILE", str(cert_path))
                # The pool is built from the configuration, so retries are set here.
                _no_retries(scoped, provisioner_module)
                with caplog.at_level(logging.WARNING):
                    core_v1 = provisioner_module._init_k8s_client()
                assert "K8S_API_SERVER_TLS_SERVER_NAME" in caplog.text
                with pytest.raises(urllib3.exceptions.MaxRetryError) as excinfo:
                    core_v1.get_api_resources()
                # The refusal must be the hostname match, not an unrelated dial failure.
                assert "doesn't match" in str(excinfo.value)
                assert "0.0.0.0" in str(excinfo.value)

            # Naming the certificate explicitly is the documented way out.
            monkeypatch.setenv("K8S_API_SERVER", f"https://localhost:{server.server_port}")
            monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(cert_path))
            monkeypatch.setenv("K8S_API_SERVER_TLS_SERVER_NAME", "localhost")
            core_v1 = provisioner_module._init_k8s_client()
            assert core_v1.get_api_resources().kind == "APIResourceList"
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


def test_k8s_api_server_respects_kubeconfig_tls_server_name(tmp_path, monkeypatch, provisioner_module):
    """A tls-server-name already set in the kubeconfig must not be overwritten."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)
    configuration.tls_server_name = "kubeconfig-name"

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    provisioner_module._init_k8s_client()

    assert configuration.tls_server_name == "kubeconfig-name"
    assert configuration.assert_hostname == "kubeconfig-name"


@pytest.mark.parametrize(
    ("kubeconfig_host", "certificate_name", "expected"),
    [
        ("https://localhost.:26443", "localhost", "localhost"),
        pytest.param(
            "https://bücher.example:26443",
            "xn--bcher-kva.example",
            "xn--bcher-kva.example",
            marks=_skip_without_utf8_locale,
        ),
    ],
    ids=["trailing-dot", "internationalized"],
)
def test_k8s_api_server_matches_the_name_the_client_would_use(tmp_path, monkeypatch, provisioner_module, kubeconfig_host, certificate_name, expected):
    """The derived name must go through the client's normalization, not be used raw.

    urllib3 IDNA-encodes and lowercases the host and strips trailing dots before
    the handshake; ``assert_hostname`` skips those steps, so a raw name would
    reject a certificate the unmodified client accepts.  The internationalized
    case writes a non-ASCII host into the kubeconfig file, which the Kubernetes
    client reads with the locale encoding, so it only runs in UTF-8 mode.
    """
    cert_path, key_path = _self_signed_pair(tmp_path, san_dns=[certificate_name])
    kubeconfig = _write_token_kubeconfig(tmp_path / "config", server=kubeconfig_host)
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        with _tls_api_server(cert_path, key_path) as server:
            monkeypatch.setenv("K8S_API_SERVER", f"https://127.0.0.1:{server.server_port}")
            monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(cert_path))
            core_v1 = provisioner_module._init_k8s_client()
            assert core_v1.api_client.configuration.assert_hostname == expected
            assert core_v1.get_api_resources().kind == "APIResourceList"
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


@pytest.mark.parametrize(
    "configured_name",
    ["LOCALHOST.", "bücher.example"],
    ids=["uppercase-trailing-dot", "internationalized"],
)
def test_k8s_api_server_normalizes_an_explicit_server_name(tmp_path, monkeypatch, provisioner_module, configured_name):
    """An operator-supplied name is matched the same way, not verbatim."""
    expected = "localhost" if configured_name.isascii() else "xn--bcher-kva.example"
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_TLS_SERVER_NAME", configured_name)

    core_v1 = provisioner_module._init_k8s_client()

    assert configuration.assert_hostname == expected
    assert _pool_kwargs(core_v1)["assert_hostname"] == expected


def test_k8s_api_server_override_survives_repeated_token_refreshes(tmp_path, monkeypatch, provisioner_module):
    """The kubeconfig reinstalls its own hook on every refresh; the override must hold.

    On unmodified code the rewrite is lost after the first refresh, because the
    kubeconfig copies its own host and TLS settings onto the live configuration.
    """
    _write_token_kubeconfig(tmp_path / "config")
    provisioner_module.KUBECONFIG_PATH = str(tmp_path / "config")
    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        core_v1 = provisioner_module._init_k8s_client()
        configuration = core_v1.api_client.configuration
        installed_hook = configuration.refresh_api_key_hook
        for _ in range(3):
            # Every request runs this before building the URL.
            assert configuration.get_api_key_with_prefix("authorization") == "Bearer test-token"
            assert configuration.host == "https://host.docker.internal:26443"
            assert configuration.verify_ssl is True
            assert configuration.assert_hostname == "127.0.0.1"
            assert configuration.refresh_api_key_hook is installed_hook
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


@pytest.mark.parametrize("rotating", [False, True], ids=["static-token", "rotating-exec"])
def test_k8s_api_server_override_survives_concurrent_token_refreshes(tmp_path, monkeypatch, provisioner_module, rotating, caplog):
    """Concurrent requests must never observe the kubeconfig's address or TLS state.

    The rotating case runs a real exec plugin per refresh, so the loader rewrites
    host and TLS settings on every call rather than replaying a stored token.  The
    SDK swallows exec failures and then leaves the configuration untouched, which
    would satisfy the address assertions on its own, so the rotating case also
    requires the plugin to have run and the published tokens to have rotated.
    """
    if rotating:
        kubeconfig = _write_rotating_exec_kubeconfig(tmp_path)
    else:
        kubeconfig = _write_token_kubeconfig(tmp_path / "config")
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)
    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    rounds = 20 if rotating else 100
    observed: list[tuple[str, bool, str | None]] = []
    tokens: list[str] = []
    errors: list[BaseException] = []
    start = threading.Barrier(4)

    def refresh_repeatedly(configuration):
        try:
            start.wait(timeout=10)
            for _ in range(rounds):
                tokens.append(configuration.get_api_key_with_prefix("authorization"))
                observed.append((configuration.host, configuration.verify_ssl, configuration.assert_hostname))
        except BaseException as exc:  # surfaced below so a worker cannot fail silently
            errors.append(exc)

    original_default = provisioner_module.k8s_client.Configuration._default
    workers = []
    try:
        with caplog.at_level(logging.ERROR):
            core_v1 = provisioner_module._init_k8s_client()
            configuration = core_v1.api_client.configuration
            workers = [threading.Thread(target=refresh_repeatedly, args=(configuration,)) for _ in range(4)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=60)
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)

    assert not any(worker.is_alive() for worker in workers)
    assert not errors
    assert len(observed) == 4 * rounds
    assert set(observed) == {("https://host.docker.internal:26443", True, "127.0.0.1")}
    if rotating:
        issued = [path.read_text(encoding="utf-8") for path in (tmp_path / "exec-invocations").iterdir()]
        # The loader is shared, so one refresh can satisfy several threads; the
        # plugin must still have run often, and every published token must be one
        # it actually issued rather than a value frozen at startup.
        assert len(issued) >= rounds
        assert set(tokens) <= {"Bearer " + token for token in issued}
        assert len(set(tokens)) > 1
        assert not caplog.records, caplog.text


def test_k8s_api_server_carries_rotated_credentials_without_reverting_the_override(tmp_path, monkeypatch, provisioner_module):
    """A rotating exec credential must reach the live configuration on every refresh.

    Dropping the credential copy-back freezes the token at its startup value while
    leaving the address intact, so a static-token kubeconfig cannot detect it.
    """
    kubeconfig = _write_rotating_exec_kubeconfig(tmp_path)
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)
    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    original_default = provisioner_module.k8s_client.Configuration._default
    tokens = []
    try:
        core_v1 = provisioner_module._init_k8s_client()
        configuration = core_v1.api_client.configuration
        installed_hook = configuration.refresh_api_key_hook
        for _ in range(3):
            tokens.append(configuration.get_api_key_with_prefix("authorization"))
            assert configuration.host == "https://host.docker.internal:26443"
            assert configuration.verify_ssl is True
            assert configuration.assert_hostname == "127.0.0.1"
            assert configuration.refresh_api_key_hook is installed_hook
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)

    issued = [path.read_text(encoding="utf-8") for path in sorted((tmp_path / "exec-invocations").iterdir())]
    assert len(issued) == 4  # one at load, then one per refresh
    assert tokens == ["Bearer " + token for token in issued[1:]]
    assert len(set(tokens)) == 3


def test_k8s_api_server_refresh_does_not_reenter_itself(tmp_path, monkeypatch, provisioner_module):
    """The private copy carries no hook, so a loader reading a key cannot recurse."""
    kubeconfig = _write_rotating_exec_kubeconfig(tmp_path)
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)
    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")

    seen_hooks = []
    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        core_v1 = provisioner_module._init_k8s_client()
        configuration = core_v1.api_client.configuration
        loader_hook = configuration.refresh_api_key_hook.__defaults__[0]

        def observing_hook(cfg):
            seen_hooks.append(cfg.refresh_api_key_hook)
            loader_hook(cfg)

        configuration.refresh_api_key_hook = lambda cfg: provisioner_module._refresh_credentials_only(cfg, observing_hook)
        configuration.get_api_key_with_prefix("authorization")
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)

    assert seen_hooks == [None]


def test_k8s_api_server_ca_file_rescues_an_unreadable_kubeconfig_ca(tmp_path, monkeypatch, provisioner_module):
    """A mounted CA must take effect even when the kubeconfig's own CA path is absent.

    The loader resolves ``certificate-authority`` while loading, so the override
    has to be applied to the config being loaded, not afterwards.
    """
    missing_ca = tmp_path / "host-only-ca.pem"
    valid_ca = tmp_path / "mounted-ca.pem"
    valid_ca.write_text("ca", encoding="utf-8")
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text(
        "apiVersion: v1\n"
        "kind: Config\n"
        "clusters:\n"
        "- name: c\n"
        "  cluster:\n"
        "    server: https://127.0.0.1:26443\n"
        f"    certificate-authority: {missing_ca.as_posix()}\n"
        "users:\n"
        "- name: u\n"
        "  user:\n"
        "    token: test-token\n"
        "contexts:\n"
        "- name: ctx\n"
        "  context:\n"
        "    cluster: c\n"
        "    user: u\n"
        "current-context: ctx\n",
        encoding="utf-8",
        newline="\n",
    )
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)
    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(valid_ca))

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        core_v1 = provisioner_module._init_k8s_client()
        configuration = core_v1.api_client.configuration
        assert configuration.ssl_ca_cert == str(valid_ca)
        assert configuration.host == "https://host.docker.internal:26443"
        assert configuration.verify_ssl is True
        assert _pool_kwargs(core_v1)["ca_certs"] == str(valid_ca)
        # The substitution is private to this load; the mounted host file is intact.
        assert missing_ca.as_posix() in kubeconfig.read_text(encoding="utf-8")
        assert str(valid_ca) not in kubeconfig.read_text(encoding="utf-8")
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


def test_k8s_api_server_ca_file_overrides_embedded_kubeconfig_ca(tmp_path, monkeypatch, provisioner_module):
    """Embedded certificate-authority-data wins in the loader, so it must be replaced too.

    A post-load override would also end up with the right pool setting, so this
    checks the loaded configuration itself: the embedded bundle must never be
    materialized as the trusted CA.
    """
    cert_path, _ = _self_signed_pair(tmp_path)
    embedded = base64.b64encode(cert_path.read_bytes()).decode("ascii")
    mounted_ca = tmp_path / "mounted-ca.pem"
    mounted_ca.write_text("ca", encoding="utf-8")
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text(
        "apiVersion: v1\n"
        "kind: Config\n"
        "clusters:\n"
        "- name: c\n"
        "  cluster:\n"
        "    server: https://127.0.0.1:26443\n"
        f"    certificate-authority-data: {embedded}\n"
        "users:\n"
        "- name: u\n"
        "  user:\n"
        "    token: test-token\n"
        "contexts:\n"
        "- name: ctx\n"
        "  context:\n"
        "    cluster: c\n"
        "    user: u\n"
        "current-context: ctx\n",
        encoding="utf-8",
        newline="\n",
    )
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)
    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(mounted_ca))

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        core_v1 = provisioner_module._init_k8s_client()
        assert _pool_kwargs(core_v1)["ca_certs"] == str(mounted_ca)
        loaded = provisioner_module.k8s_client.Configuration._default
        # The loader materializes embedded data as a private file; it must hold
        # the mounted bundle, never the kubeconfig's own embedded CA.
        assert pathlib.Path(loaded.ssl_ca_cert).read_bytes() == mounted_ca.read_bytes()
        # The host kubeconfig is never rewritten by the substitution.
        assert f"certificate-authority-data: {embedded}" in kubeconfig.read_text(encoding="utf-8")
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


def test_k8s_api_server_ca_file_reaches_the_exec_plugin_cluster_info(tmp_path, monkeypatch, provisioner_module):
    """The exec plugin must receive the mounted CA in its cluster info.

    The loader hands the cluster dict to the plugin through
    ``KUBERNETES_EXEC_INFO``, and the plugin reads ``certificate-authority-data``
    from it. Replacing the kubeconfig CA must therefore embed the mounted bundle
    rather than drop the field, or the plugin fails and no bearer token is set.
    """
    mounted_ca = tmp_path / "mounted-ca.pem"
    mounted_ca.write_text("mounted-ca", encoding="utf-8")
    plugin = tmp_path / "read_cluster_ca.py"
    plugin.write_text(
        "import base64, json, os, pathlib, sys\n"
        "info = json.loads(os.environ['KUBERNETES_EXEC_INFO'])\n"
        "data = info['spec']['cluster'].get('certificate-authority-data')\n"
        "expected = pathlib.Path(sys.argv[1]).read_bytes()\n"
        "if data is None or base64.b64decode(data) != expected:\n"
        "    sys.exit('cluster CA missing or wrong')\n"
        "print(json.dumps({'apiVersion': 'client.authentication.k8s.io/v1beta1',\n"
        "                  'kind': 'ExecCredential',\n"
        "                  'status': {'token': 'exec-token'}}))\n",
        encoding="utf-8",
        newline="\n",
    )
    embedded = base64.b64encode(b"kubeconfig-ca").decode("ascii")
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text(
        "apiVersion: v1\n"
        "kind: Config\n"
        "clusters:\n"
        "- name: c\n"
        "  cluster:\n"
        "    server: https://127.0.0.1:26443\n"
        f"    certificate-authority-data: {embedded}\n"
        "users:\n"
        "- name: u\n"
        "  user:\n"
        "    exec:\n"
        "      apiVersion: client.authentication.k8s.io/v1beta1\n"
        f"      command: {sys.executable}\n"
        "      args:\n"
        "      - -I\n"
        f"      - {plugin.as_posix()}\n"
        f"      - {mounted_ca.as_posix()}\n"
        "      provideClusterInfo: true\n"
        "contexts:\n"
        "- name: ctx\n"
        "  context:\n"
        "    cluster: c\n"
        "    user: u\n"
        "current-context: ctx\n",
        encoding="utf-8",
        newline="\n",
    )
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)

    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(mounted_ca))

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        core_v1 = provisioner_module._init_k8s_client()
        assert core_v1.api_client.configuration.api_key.get("authorization") == "Bearer exec-token"
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


@_skip_ip_san_match
def test_k8s_api_server_accepts_a_matching_certificate_over_tls(tmp_path, monkeypatch, provisioner_module):
    """The rewritten address must accept a certificate issued for the kubeconfig host.

    The server listens on 127.0.0.1 but is addressed as localhost, mirroring the
    container rewrite, and its certificate carries the 127.0.0.1 IP SAN.
    """
    cert_path, key_path = _self_signed_pair(tmp_path)
    kubeconfig = _write_token_kubeconfig(tmp_path / "config")
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        with _tls_api_server(cert_path, key_path) as server:
            monkeypatch.setenv("K8S_API_SERVER", f"https://localhost:{server.server_port}")
            monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(cert_path))
            core_v1 = provisioner_module._init_k8s_client()
            assert core_v1.get_api_resources().group_version == "v1"
            # A second call goes through the credential refresh hook again.
            assert core_v1.get_api_resources().kind == "APIResourceList"
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


def test_k8s_api_server_rejects_an_untrusted_certificate_over_tls(tmp_path, monkeypatch, provisioner_module):
    """A certificate from an unknown CA must be refused, not silently trusted."""
    cert_path, key_path = _self_signed_pair(tmp_path, name="server")
    other_ca_path, _ = _self_signed_pair(tmp_path, name="unrelated")
    kubeconfig = _write_token_kubeconfig(tmp_path / "config")
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)

    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        with _tls_api_server(cert_path, key_path) as server:
            monkeypatch.setenv("K8S_API_SERVER", f"https://localhost:{server.server_port}")
            monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(other_ca_path))
            _no_retries(monkeypatch, provisioner_module)
            core_v1 = provisioner_module._init_k8s_client()
            with pytest.raises(urllib3.exceptions.MaxRetryError) as excinfo:
                core_v1.get_api_resources()
            assert "CERTIFICATE_VERIFY_FAILED" in str(excinfo.value)
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


def test_k8s_api_server_override_holds_across_real_requests(tmp_path, monkeypatch, provisioner_module):
    """The guarantee must hold through real HTTP requests, not just the hook call.

    Uses a rotating exec credential, so every request runs the refresh that used
    to rewrite the address.
    """
    cert_path, key_path = _self_signed_pair(tmp_path)
    kubeconfig = _write_rotating_exec_kubeconfig(tmp_path)
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)
    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    original_default = provisioner_module.k8s_client.Configuration._default
    try:
        with _tls_api_server(cert_path, key_path) as server:
            monkeypatch.setenv("K8S_API_SERVER", f"https://localhost:{server.server_port}")
            monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(cert_path))
            core_v1 = provisioner_module._init_k8s_client()
            configuration = core_v1.api_client.configuration
            for _ in range(3):
                assert core_v1.get_api_resources().kind == "APIResourceList"
                assert configuration.host == f"https://localhost:{server.server_port}"
                assert configuration.verify_ssl is True
                assert configuration.assert_hostname == "127.0.0.1"
    finally:
        provisioner_module.k8s_client.Configuration.set_default(original_default)


def test_k8s_api_server_ca_file_reports_a_kubeconfig_without_a_current_context(tmp_path, monkeypatch, provisioner_module):
    """A kubeconfig the substitution cannot navigate fails with a stated reason."""
    valid_ca = tmp_path / "mounted-ca.pem"
    valid_ca.write_text("ca", encoding="utf-8")
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text(
        "apiVersion: v1\nkind: Config\nclusters:\n- name: c\n  cluster:\n    server: https://127.0.0.1:26443\n",
        encoding="utf-8",
        newline="\n",
    )
    provisioner_module.KUBECONFIG_PATH = str(kubeconfig)
    for name in _TLS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("K8S_API_SERVER", "https://host.docker.internal:26443")
    monkeypatch.setenv("K8S_API_SERVER_CA_FILE", str(valid_ca))

    with pytest.raises(RuntimeError, match="current-context"):
        provisioner_module._init_k8s_client()


def test_k8s_api_server_absent_keeps_default_client(tmp_path, monkeypatch, provisioner_module):
    """Without the override the provisioner should use the loaded kubeconfig client."""
    configuration = _prepare_api_server_override(monkeypatch, provisioner_module, tmp_path)

    def fail(*args, **kwargs):
        raise AssertionError("the override path must not run without K8S_API_SERVER")

    monkeypatch.setattr(provisioner_module, "_configure_k8s_api_tls", fail)

    core_v1 = provisioner_module._init_k8s_client()

    assert isinstance(core_v1, provisioner_module.k8s_client.CoreV1Api)
    assert configuration.host == "https://127.0.0.1:26443"
