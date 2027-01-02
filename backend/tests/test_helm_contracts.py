"""Helm chart rendering and secret/mount/prereq contract tests (`deploy/helm/deer-flow`), and the published images the chart pulls."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import time
import tomllib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import call, patch
from urllib.parse import unquote, urlsplit

import pytest
import yaml
from _gateway_shutdown_budget import lifespan_shutdown_seconds
from cryptography.fernet import Fernet
from support.shell import require_posix_sh

from deerflow.config.app_config import AppConfig
from deerflow.config.credentials_key import CREDENTIALS_KEY_ENV_VAR, parse_credentials_keys

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART = REPO_ROOT / "deploy" / "helm" / "deer-flow"
VALUES = CHART / "values.yaml"
APP_SECRET_TEMPLATE = CHART / "templates" / "secret-app.yaml"
GATEWAY_TEMPLATE = CHART / "templates" / "gateway-deployment.yaml"
README = CHART / "README.md"
NOTES = CHART / "templates" / "NOTES.txt"


def _render_chart(*settings: str, release: str = "deer-flow", helm_args: tuple[str, ...] = ()) -> list[dict]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is unavailable")
    command = [helm, "template", release, str(CHART), *helm_args]
    for setting in settings:
        command.extend(["--set", setting])
    rendered = subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8").stdout
    return [document for document in yaml.safe_load_all(rendered) if isinstance(document, dict)]


def _render_chart_with_fixed_app_secret(*settings: str) -> list[dict]:
    return _render_chart("existingAppSecret=fixed-app-secret", *settings, release=RELEASE)


def _values() -> dict:
    return yaml.safe_load(VALUES.read_text(encoding="utf-8"))


def _rendered_config() -> dict:
    return yaml.safe_load(_values()["config"])


def _by_kind(documents: list[dict], kind: str, name_suffix: str) -> dict:
    return next(document for document in documents if document.get("kind") == kind and document.get("metadata", {}).get("name", "").endswith(name_suffix))


def _env(container: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in container.get("env", [])}


def _container(documents: list[dict], workload_suffix: str, container_name: str | None = None) -> dict:
    if container_name is None:
        workload = next(document for document in documents if document.get("kind") in {"Deployment", "StatefulSet"} and document["metadata"]["name"].endswith(f"-{workload_suffix}"))
        target = workload_suffix
    else:
        workload = _by_kind(documents, "Deployment", workload_suffix)
        target = container_name
    return next(container for container in workload["spec"]["template"]["spec"]["containers"] if container["name"] == target)


def _secret_ref(container: dict, env_name: str) -> dict:
    return _env(container)[env_name]["valueFrom"]["secretKeyRef"]


# --- test_helm_credentials_key ---

_FERNET_KEY = re.compile(r"[A-Za-z0-9_-]{43}=")


def _app_secret(documents: list[dict]) -> dict:
    return next(document for document in documents if document.get("kind") == "Secret" and document["metadata"]["name"].endswith("-app"))


def _gateway(documents: list[dict]) -> dict:
    deployment = next(document for document in documents if document.get("kind") == "Deployment" and document["metadata"]["name"].endswith("-gateway"))
    return next(container for container in deployment["spec"]["template"]["spec"]["containers"] if container["name"] == "gateway")


def test_rendered_app_secret_carries_a_valid_fernet_key() -> None:
    key = _app_secret(_render_chart())["stringData"][CREDENTIALS_KEY_ENV_VAR]

    assert _FERNET_KEY.fullmatch(key), "must be urlsafe base64 of 32 bytes"
    assert len(base64.urlsafe_b64decode(key)) == 32
    Fernet(key)
    assert parse_credentials_keys(key) == [key], "the Gateway's own parser must accept the generated key"


def test_each_fresh_render_generates_an_independent_key() -> None:
    """randBytes, not a constant: two installs must not share a key."""
    first = _app_secret(_render_chart())["stringData"][CREDENTIALS_KEY_ENV_VAR]
    second = _app_secret(_render_chart())["stringData"][CREDENTIALS_KEY_ENV_VAR]
    assert first != second


def test_app_secret_template_preserves_the_key_across_upgrades() -> None:
    """``helm template`` never sees ``lookup`` results, so pin the preservation in the source."""
    template = APP_SECRET_TEMPLATE.read_text(encoding="utf-8")
    assert f'index $prev.data "{CREDENTIALS_KEY_ENV_VAR}"' in template, "a regenerated key would make every stored credential unreadable"
    assert f"{CREDENTIALS_KEY_ENV_VAR}: {{{{ $credentialsKey | quote }}}}" in template
    assert 'randBytes 32 | replace "+" "-" | replace "/" "_"' in template


@pytest.mark.parametrize("replicas", ["1", "3"])
def test_gateway_reads_the_key_from_the_app_secret(replicas: str) -> None:
    gateway = _gateway(_render_chart(f"gateway.replicas={replicas}"))
    reference = _env(gateway)[CREDENTIALS_KEY_ENV_VAR]["valueFrom"]["secretKeyRef"]

    assert reference["name"].endswith("-app")
    assert reference["key"] == CREDENTIALS_KEY_ENV_VAR
    # Optional so a user-managed existingAppSecret without the key still boots: the
    # Gateway's own startup gate refuses a multi-instance deployment that stores
    # credentials without it, and leaves the others alone.
    assert reference["optional"] is True


def test_existing_app_secret_is_honored_for_the_key() -> None:
    documents = _render_chart("existingAppSecret=my-app-secret")
    assert not any(document.get("kind") == "Secret" and document["metadata"]["name"].endswith("-app") for document in documents)
    assert _env(_gateway(documents))[CREDENTIALS_KEY_ENV_VAR]["valueFrom"]["secretKeyRef"]["name"] == "my-app-secret"


def test_docs_mention_the_key() -> None:
    for document in (README, NOTES, VALUES):
        assert CREDENTIALS_KEY_ENV_VAR in document.read_text(encoding="utf-8"), document.name
    assert ".credentials_key" in README.read_text(encoding="utf-8"), "the README must say how to keep an auto-generated key"


# --- test_helm_database_secret_precedence ---

RELEASE = "deer-flow"


@pytest.mark.parametrize(("component", "url_env"), [("postgres", "DATABASE_URL"), ("redis", "DEER_FLOW_STREAM_BRIDGE_REDIS_URL")])
def test_bundled_names_fit_generated_pod_fields_and_match_connection_urls(component: str, url_env: str) -> None:
    suffix = f"-deer-flow-{component}"
    boundary = "a" * (52 - len(suffix))
    service_boundary = "a" * (63 - len(suffix))
    longest = "a" * 53
    same_prefix = longest[:-1] + "b"
    names = {}
    for release in (boundary, boundary + "a", service_boundary, longest, same_prefix):
        documents = _render_chart(release=release)
        resources = {doc["kind"]: doc for doc in documents if doc["metadata"].get("labels", {}).get("app.kubernetes.io/component") == component}
        name = resources["Service"]["metadata"]["name"]
        assert len(name) <= 63, name
        assert re.fullmatch(r"[a-z]([-a-z0-9]*[a-z0-9])?", name)
        workload = resources["StatefulSet"]
        workload_name = workload["metadata"]["name"]
        assert workload_name == workload["spec"]["serviceName"] == name
        pod_hostname = f"{workload_name}-0"
        revision_label = f"{workload_name}-6f87d6b8c9"  # A ten-character controller revision hash.
        assert len(pod_hostname) <= 63, pod_hostname
        assert len(revision_label) <= 63, revision_label
        (claim,) = workload["spec"]["volumeClaimTemplates"]
        assert claim["metadata"]["name"] == "data"

        secret = resources["Secret"]
        ref = _secret_ref(_container(documents, "gateway"), url_env)
        assert ref["name"] == secret["metadata"]["name"] == release + suffix
        assert urlsplit(secret["stringData"][ref["key"]]).hostname == name
        annotations = _gateway_deployment(documents)["spec"]["template"]["metadata"]["annotations"]
        assert annotations[f"deerflow.tech/{component}-service"] == name
        names[release] = name

    assert names[boundary] == boundary + suffix
    assert names[longest] != names[same_prefix]


@pytest.fixture
def helm_claim_api(tmp_path: Path):
    """Let Helm perform read-only discovery and lookups against synthetic API objects."""
    helm = shutil.which("helm")
    if not helm or "--dry-run=server" not in subprocess.check_output([helm, "template", "--help"], text=True, encoding="utf-8"):
        pytest.skip("requires Helm with server-side dry run")
    # Helm 4 checks cluster reachability and resolves the chart's resource kinds on server dry runs.
    groups = []
    objects = {
        "/version": {"major": "1", "minor": "32", "gitVersion": "v1.32.0"},
        "/api": {"apiVersion": "v1", "kind": "APIVersions", "versions": ["v1"]},
        "/apis": {"apiVersion": "v1", "kind": "APIGroupList", "groups": groups},
    }
    for version, kinds in {
        "v1": ["ConfigMap", "PersistentVolumeClaim", "Secret", "Service", "ServiceAccount"],
        "apps/v1": ["Deployment", "StatefulSet"],
        "networking.k8s.io/v1": ["Ingress"],
        "rbac.authorization.k8s.io/v1": ["ClusterRole", "ClusterRoleBinding", "Role", "RoleBinding"],
    }.items():
        path = "/api/v1"
        if "/" in version:
            group, short_version = version.split("/")
            entry = {"groupVersion": version, "version": short_version}
            groups.append({"name": group, "versions": [entry], "preferredVersion": entry})
            path = f"/apis/{version}"
        resources = [
            {
                "kind": kind,
                "name": "ingresses" if kind == "Ingress" else kind.lower() + "s",
                "namespaced": kind not in {"ClusterRole", "ClusterRoleBinding"},
                "verbs": ["get"],
            }
            for kind in kinds
        ]
        objects[path] = {"apiVersion": "v1", "kind": "APIResourceList", "groupVersion": version, "resources": resources}

    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            obj = objects.get(urlsplit(self.path).path)
            self.send_response(200 if obj else 404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(obj or {"apiVersion": "v1", "kind": "Status", "reason": "NotFound", "code": 404}).encode())

    config = tmp_path / "kubeconfig"
    config.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8", newline="\n")
    with HTTPServer(("127.0.0.1", 0), Api) as server:
        # shutdown() waits for the next poll, which defaults to half a second.
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            connection = ("--kubeconfig", str(config), "--kube-apiserver", f"http://127.0.0.1:{server.server_port}")
            # The synthetic API serves discovery and object lookups only.
            yield objects, (*connection, "--dry-run=server", "--disable-openapi-validation")
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("component", ["postgres", "redis"])
@pytest.mark.parametrize("mode_args", [(), ("--is-upgrade",)], ids=["install", "upgrade"])
def test_bundled_install_and_upgrade_detect_an_unmigrated_data_claim(helm_claim_api, component: str, mode_args: tuple[str, ...]) -> None:
    objects, connection_args = helm_claim_api
    helm_args = connection_args + mode_args
    # A 53-character legacy StatefulSet can have a populated claim from an earlier revision.
    release = "a" * (53 - len(f"-deer-flow-{component}"))
    namespace = "bundled-data"
    docs = _render_chart(f"namespace={namespace}", release=release, helm_args=helm_args)
    workload = next(doc for doc in docs if doc["kind"] == "StatefulSet" and doc["metadata"]["labels"]["app.kubernetes.io/component"] == component)
    (claim,) = workload["spec"]["volumeClaimTemplates"]
    claim_prefix = claim["metadata"]["name"]
    old = f"{claim_prefix}-{release}-deer-flow-{component}-0"
    new = f"{claim_prefix}-{workload['metadata']['name']}-0"
    assert old != new
    api = f"/api/v1/namespaces/{namespace}/persistentvolumeclaims/"
    objects[api + old] = {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": old, "namespace": namespace}}
    with pytest.raises(subprocess.CalledProcessError) as error:
        _render_chart(f"namespace={namespace}", release=release, helm_args=helm_args)
    assert f"{namespace}/{old}" in error.value.stderr
    assert f"{namespace}/{new}" in error.value.stderr

    objects[api + new] = {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": new, "namespace": namespace}}
    _render_chart(f"namespace={namespace}", release=release, helm_args=helm_args)


def _postgres_secrets(documents: list[dict]) -> list[str]:
    return sorted(document["metadata"]["name"] for document in documents if document.get("kind") == "Secret" and document["metadata"]["name"].endswith("-postgres"))


def test_explicit_postgres_password_survives_offline_rerender() -> None:
    password = "sample@%40"
    setting = f"postgresql.auth.password={password}"
    first = _by_kind(_render_chart(setting), "Secret", "-postgres")["stringData"]
    second = _by_kind(_render_chart(setting), "Secret", "-postgres")["stringData"]

    assert first == second
    assert first["postgres-password"] == password
    assert unquote(urlsplit(first["database-url"]).password or "") == password


def test_upgrade_preserves_installed_postgres_password_over_configured_value(helm_claim_api) -> None:
    objects, connection_args = helm_claim_api
    installed_password = "installed@%40"
    metadata = _by_kind(_render_chart(), "Secret", "-postgres")["metadata"]
    objects[f"/api/v1/namespaces/{metadata['namespace']}/secrets/{metadata['name']}"] = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": metadata,
        "data": {"postgres-password": base64.b64encode(installed_password.encode()).decode()},
    }

    documents = _render_chart("postgresql.auth.password=stale-config", helm_args=(*connection_args, "--is-upgrade"))
    data = _by_kind(documents, "Secret", "-postgres")["stringData"]
    assert data["postgres-password"] == installed_password
    assert unquote(urlsplit(data["database-url"]).password or "") == installed_password


def test_chart_managed_postgres_rejects_boolean_password() -> None:
    with pytest.raises(subprocess.CalledProcessError) as error:
        _render_chart("postgresql.auth.password=false")
    assert "postgresql.auth.password must be a string" in error.value.stderr


def test_external_postgres_url_ignores_bundled_password() -> None:
    dsn = "postgresql://operator:example@external-db:5432/app"
    documents = _render_chart("postgresql.enabled=false", f"postgresql.external.databaseUrl={dsn}", "postgresql.auth.password=false")
    secret = _by_kind(documents, "Secret", "-postgres")
    assert secret["stringData"] == {"database-url": dsn}


def test_gateway_rolls_when_chart_managed_external_postgres_url_changes(helm_claim_api) -> None:
    objects, connection = helm_claim_api
    key = "deerflow.tech/postgres-revision"
    dsn = "postgresql://user:example@db-a:5432/app"

    def render(url: str, *settings: str) -> tuple[dict, dict, str]:
        docs = _render_chart("postgresql.enabled=false", f"postgresql.external.databaseUrl={url}", *settings, helm_args=(*connection, "--is-upgrade"))
        secret = _by_kind(docs, "Secret", "-postgres")
        template = _gateway_deployment(docs)["spec"]["template"]
        ref = _secret_ref(_gateway(docs), "DATABASE_URL")
        assert ref["name"] == secret["metadata"]["name"]
        assert not ref.get("optional", False)
        assert secret["stringData"]["database-url"] == url
        assert secret["metadata"]["annotations"][key] == template["metadata"]["annotations"][key]
        # The API stores stringData as base64-encoded entries in data.
        data = secret.setdefault("data", {})
        for name, value in secret.pop("stringData").items():
            data[name] = base64.b64encode(value.encode()).decode()
        assert base64.b64decode(data[ref["key"]]).decode() == url
        return secret, template, ref["key"]

    # helm template simulates release revision 1. Seed a distinct installed revision.
    old_secret, old_template, _ = render(dsn, "postgresql.external.rolloutRevision=previous")
    meta = old_secret["metadata"]
    path = f"/api/v1/namespaces/{meta['namespace']}/secrets/{meta['name']}"
    objects[path] = old_secret
    _, unchanged, _ = render(dsn)
    assert unchanged == old_template

    replacements = []
    for url in (dsn.replace("db-a", "db-b"), dsn.replace("example", "rotated")):
        objects[path] = old_secret
        secret, template, required_key = render(url)
        assert required_key not in old_secret["data"], "a stale cached Secret must not satisfy a replacement Pod"
        assert template["metadata"]["annotations"][key] == "helm-1"
        assert "checksum/postgres-url" not in template["metadata"]["annotations"]
        replacements.append(template)

        objects[path] = secret
        _, unchanged, _ = render(url)
        assert unchanged == template

    # Neither the host nor the password influences the public Pod template.
    assert replacements[0] == replacements[1]


def test_offline_external_postgres_rollout_revision() -> None:
    def template(host: str, revision: str) -> dict:
        docs = _render_chart("postgresql.enabled=false", f"postgresql.external.databaseUrl=postgresql://{host}/app", f"postgresql.external.rolloutRevision={revision}")
        return _gateway_deployment(docs)["spec"]["template"]

    assert template("db-a", "first") == template("db-b", "first")
    assert template("db-b", "first") != template("db-b", "second")


@pytest.mark.parametrize("setting", ["postgresql.external.existingSecret", "postgresql.existingSecret"])
def test_gateway_ignores_external_postgres_url_with_user_secret(setting: str) -> None:
    documents = _render_chart("postgresql.enabled=false", "postgresql.external.databaseUrl=postgresql://unused/app", f"{setting}=custom-pg")
    annotations = _gateway_deployment(documents)["spec"]["template"]["metadata"]["annotations"]
    assert "deerflow.tech/postgres-revision" not in annotations


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ((), None),
        (("postgresql.existingSecret=custom-pg",), "custom-pg"),
        (("postgresql.existingSecret=custom-pg", "postgresql.auth.password=false"), "custom-pg"),
        (("postgresql.external.existingSecret=ext-pg",), "ext-pg"),
        (("postgresql.existingSecret=custom-pg", "postgresql.external.existingSecret=ext-pg"), "ext-pg"),
        # Falsy non-string values are how people spell "not set" in values.yaml.
        # The old if/else-if treated them as unset, and the helper has to keep
        # doing that: `or` returns its last operand even when it is falsy, which
        # would name the Secret `false`. `default ""` yields an empty string
        # instead, so the chart-managed branch is taken.
        (("postgresql.existingSecret=false",), None),
        (("postgresql.external.existingSecret=false", "postgresql.existingSecret=false"), None),
    ],
    ids=[
        "chart-managed",
        "existing-secret",
        "existing-secret-ignores-bundled-password",
        "external-secret",
        "external-wins",
        "existing-secret-false",
        "both-secrets-false",
    ],
)
def test_gateway_and_postgres_resolve_the_same_secret(settings: tuple[str, ...], expected: str | None) -> None:
    documents = _render_chart_with_fixed_app_secret(*settings)

    gateway_ref = _secret_ref(_container(documents, "gateway"), "DATABASE_URL")
    postgres_ref = _secret_ref(_container(documents, "postgres"), "POSTGRES_PASSWORD")
    assert gateway_ref["key"] == "database-url"
    assert postgres_ref["key"] == "postgres-password"

    # The point of the shared helper: both consumers name the same Secret, so a
    # source added to one of them cannot silently split the credentials.
    assert gateway_ref["name"] == postgres_ref["name"]

    secrets = _postgres_secrets(documents)
    if expected is None:
        # Chart-managed branch: the chart creates the Secret the consumers name.
        assert secrets == [gateway_ref["name"]]
    else:
        # User-managed branches: the Secret must already exist, so rendering one
        # would shadow the operator's.
        assert gateway_ref["name"] == expected
        assert secrets == []


# --- Bundled PostgreSQL data directory ---

PG_VOLUME_ROOT = "/var/lib/postgresql/data"
requires_postgres_docker = pytest.mark.skipif(os.getenv("DEERFLOW_TEST_HELM_POSTGRES") != "1", reason="set DEERFLOW_TEST_HELM_POSTGRES=1 to run the Docker-backed Helm tests")


@pytest.mark.parametrize(
    ("settings", "chart_managed"),
    [
        pytest.param(("postgresql.image.repository=mirror.example.com/library/postgres",), True, id="canonical-mirror"),
        pytest.param(("postgresql.image.repository=mirror.example.com/team/postgres",), False, id="custom-repository"),
        pytest.param(("postgresql.image.tag=16-trixie", "postgresql.image.useChartDataDirectory=true"), True, id="explicit-opt-in"),
        pytest.param(("postgresql.image.useChartDataDirectory=false",), False, id="explicit-opt-out"),
    ],
)
def test_postgres_image_data_directory_settings(settings: tuple[str, ...], chart_managed: bool) -> None:
    postgres = _container(_render_chart(*settings), "postgres")
    if chart_managed:
        default = _container(_render_chart(), "postgres")
        assert postgres["command"] == default["command"]
        assert _env(postgres)["PGDATA"] == _env(default)["PGDATA"]
    else:
        assert "command" not in postgres
        assert "PGDATA" not in _env(postgres)


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
    if check:
        assert result.returncode == 0, result.stdout
    return result


_TRANSIENT_PULL_ERROR = re.compile(
    r"(?:^|:\s+|\b(?:http|status(?: code)?)\s+)(?:500|502|503|504)\b"
    r"|\b(?:connection reset|connection timed out|i/o timeout|TLS handshake timeout|context deadline exceeded|Client\.Timeout exceeded)\b",
    re.IGNORECASE | re.MULTILINE,
)


def _ensure_docker_image(image: str) -> None:
    cached = _docker("image", "inspect", image, check=False)
    if cached.returncode == 0:
        return
    assert "No such image" in cached.stdout or "No such object" in cached.stdout, cached.stdout

    # Retry only the download, before creating a volume or starting PostgreSQL.
    for delay in (5, 10, None):
        try:
            pull = _docker("pull", image, check=False)
        except subprocess.TimeoutExpired:
            if delay is None:
                raise
        else:
            if pull.returncode == 0:
                return
            if delay is None or not _TRANSIENT_PULL_ERROR.search(pull.stdout):
                raise AssertionError(pull.stdout)
        time.sleep(delay)


def test_cached_postgres_image_needs_no_pull() -> None:
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
        _ensure_docker_image("postgres:16")
    assert [c.args[0] for c in run.call_args_list] == [["docker", "image", "inspect", "postgres:16"]]


@pytest.mark.parametrize(
    ("errors", "delays", "failure"),
    [
        pytest.param([], [], None, id="first-pull-succeeds"),
        pytest.param(["failed to fetch oauth token: 502 Bad Gateway"], [5], None, id="token-endpoint"),
        pytest.param(["unexpected status from HEAD request: 503 Service Unavailable", "connection reset by peer"], [5, 10], None, id="manifest-and-reset"),
        pytest.param(["net/http: TLS handshake timeout"], [5], None, id="network-timeout"),
        pytest.param(["500 Internal Server Error", "504 Gateway Timeout", "blob download: 502 Bad Gateway"], [5, 10], "blob download", id="retries-exhausted"),
        pytest.param(["manifest for postgres:502 not found: manifest unknown"], [], "manifest unknown", id="invalid-tag"),
        pytest.param(["unauthorized: authentication required"], [], "unauthorized", id="unauthorized"),
        pytest.param(["pull access denied"], [], "access denied", id="permission-denied"),
    ],
)
def test_postgres_image_pull_retries(errors: list[str], delays: list[int], failure: str | None) -> None:
    image = "mirror.example.com/library/postgres:16"
    results = [subprocess.CompletedProcess([], 1, f"No such image: {image}")]
    results.extend(subprocess.CompletedProcess([], 1, error) for error in errors)
    if not failure:
        results.append(subprocess.CompletedProcess([], 0, ""))
    with patch.object(subprocess, "run", side_effect=results) as run, patch("time.sleep") as sleep:
        if failure:
            with pytest.raises(AssertionError, match=failure):
                _ensure_docker_image(image)
        else:
            _ensure_docker_image(image)
    assert [c.args[0] for c in run.call_args_list] == [["docker", "image", "inspect", image]] + [["docker", "pull", image]] * (1 + len(delays))
    assert sleep.call_args_list == [call(delay) for delay in delays]


def test_postgres_image_pull_timeout_is_bounded() -> None:
    missing = subprocess.CompletedProcess([], 1, "No such image: postgres:16")
    timeout = subprocess.TimeoutExpired(["docker", "pull", "postgres:16"], 120)
    with patch.object(subprocess, "run", side_effect=[missing, timeout, timeout, timeout]) as run, patch("time.sleep") as sleep:
        with pytest.raises(subprocess.TimeoutExpired):
            _ensure_docker_image("postgres:16")
    assert run.call_count == 4
    assert sleep.call_args_list == [call(5), call(10)]


def test_postgres_start_failure_is_not_retried() -> None:
    postgres = {"image": "postgres:16", "volumeMounts": [{"name": "data", "mountPath": PG_VOLUME_ROOT}], "env": []}
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 125, "connection reset by peer")) as run:
        with pytest.raises(AssertionError, match="connection reset"):
            _query_postgres_volume(postgres, "volume", "SELECT 1")
    run.assert_called_once()
    assert "--pull=never" in run.call_args.args[0]


def _query_postgres_volume(postgres: dict, data: str, sql: str, *, legacy_entrypoint: bool = False) -> list[str]:
    mount = _named(postgres["volumeMounts"], "data")["mountPath"]
    options = ["--network=none", "--user", "999:999", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--mount", f"type=volume,src={data},dst={mount},volume-nocopy"]
    for env in postgres["env"]:
        if "value" in env and not (legacy_entrypoint and env["name"] == "PGDATA"):
            options.extend(["--env", f"{env['name']}={env['value']}"])
    command = [] if legacy_entrypoint else postgres.get("command", [])
    if command:
        options.extend(["--entrypoint", command[0]])
    server = _docker("run", "--pull=never", "-d", *options, "--env", "POSTGRES_PASSWORD=volume-test", postgres["image"], *command[1:]).stdout.strip()
    try:
        # TCP becomes available only after the temporary bootstrap server has stopped.
        query = """
            until pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"; do sleep 0.2; done
            readlink -f "$PGDATA"
            exec psql -XAtq -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"
        """
        rows = _docker("exec", server, "sh", "-ec", query, "sh", sql).stdout.splitlines()
        _docker("stop", server)
        return rows
    finally:
        print(_docker("logs", server, check=False).stdout)
        _docker("rm", "-fv", server)


@requires_postgres_docker
@pytest.mark.parametrize("legacy_root", [False, True], ids=["new-group-writable-volume", "existing-root-database"])
def test_postgres_reopens_the_same_database_on_its_volume(legacy_root: bool) -> None:
    pod = _by_kind(_render_chart(), "StatefulSet", "-postgres")["spec"]["template"]["spec"]
    security = pod["securityContext"]
    assert (security["runAsUser"], security["runAsGroup"], security["fsGroup"]) == (999, 999, 999)
    postgres = _named(pod["containers"], "postgres")
    _ensure_docker_image(postgres["image"])
    owner, mode = ("999:999", "0700") if legacy_root else ("0:0", "0777")
    directory = PG_VOLUME_ROOT if legacy_root else f"{PG_VOLUME_ROOT}/pgdata"
    data = _docker("volume", "create").stdout.strip()
    try:
        _docker("run", "--pull=never", "--rm", "--network=none", "-v", f"{data}:/volume", "--entrypoint", "sh", postgres["image"], "-ec", 'chown "$1" /volume && chmod "$2" /volume', "sh", owner, mode)
        create = "CREATE TABLE helm_marker (v text); INSERT INTO helm_marker VALUES ('preserved'); SELECT system_identifier FROM pg_control_system()"
        path, system_id = _query_postgres_volume(postgres, data, create, legacy_entrypoint=legacy_root)
        assert path == directory
        query = "SELECT system_identifier, v FROM pg_control_system() CROSS JOIN helm_marker"
        assert _query_postgres_volume(postgres, data, query) == [directory, f"{system_id}|preserved"]
    finally:
        _docker("volume", "rm", data)


# --- test_helm_extensions_config_writable ---

RUNTIME_CONFIG_PATH = "/app/backend/.deer-flow/extensions-config/extensions_config.json"


def _gateway_deployment(documents: list[dict]) -> dict:
    return next(document for document in documents if document.get("kind") == "Deployment" and document["metadata"]["name"].endswith("-gateway"))


def _named(items: list[dict], name: str) -> dict:
    return next(item for item in items if item["name"] == name)


def test_helm_template_seeds_a_directory_backed_writable_extensions_config() -> None:
    template = GATEWAY_TEMPLATE.read_text(encoding="utf-8")
    assert f"value: {RUNTIME_CONFIG_PATH}" in template
    assert "name: init-extensions" in template
    assert "cp /extensions-seed/extensions_config.json /extensions-runtime/extensions_config.json" in template
    assert "mountPath: /extensions-seed" in template
    assert "mountPath: /app/backend/extensions_config.json" not in template
    assert "subPath: extensions_config.json" not in template


@pytest.mark.parametrize("persistence_enabled", [True, False])
def test_rendered_helm_extensions_config_is_writable_and_seeded(persistence_enabled: bool) -> None:
    documents = _render_chart(f"persistence.home.enabled={str(persistence_enabled).lower()}")
    deployment = _gateway_deployment(documents)
    pod_spec = deployment["spec"]["template"]["spec"]
    gateway = _named(pod_spec["containers"], "gateway")
    init_extensions = _named(pod_spec["initContainers"], "init-extensions")

    env = {item["name"]: item for item in gateway["env"]}
    assert env["DEER_FLOW_EXTENSIONS_CONFIG_PATH"]["value"] == RUNTIME_CONFIG_PATH

    seed_mount = _named(init_extensions["volumeMounts"], "extensions-seed")
    assert seed_mount["mountPath"] == "/extensions-seed"
    assert seed_mount["readOnly"] is True
    runtime_mount = _named(init_extensions["volumeMounts"], "home")
    assert runtime_mount["mountPath"] == "/extensions-runtime"
    assert runtime_mount["subPath"] == "deer-flow/extensions-config"

    home_mount = _named(gateway["volumeMounts"], "home")
    assert home_mount["mountPath"] == "/app/backend/.deer-flow"
    assert home_mount["subPath"] == "deer-flow"
    assert "readOnly" not in home_mount

    volumes = {item["name"]: item for item in pod_spec["volumes"]}
    assert volumes["extensions-seed"]["configMap"]["name"].endswith("-extensions")
    if persistence_enabled:
        assert volumes["home"]["persistentVolumeClaim"]["claimName"].endswith("-home")
    else:
        assert volumes["home"]["emptyDir"] == {}


@pytest.mark.parametrize("persistence_enabled", [True, False])
def test_runtime_extensions_live_in_their_own_directory_on_the_home_volume(persistence_enabled: bool) -> None:
    template = GATEWAY_TEMPLATE.read_text(encoding="utf-8")
    assert "/home-pvc/deer-flow/extensions" in template, "init-home must create the extensions directory so uid 1000 can write it"

    pod_spec = _gateway_deployment(_render_chart(f"persistence.home.enabled={str(persistence_enabled).lower()}"))["spec"]["template"]["spec"]
    gateway = _named(pod_spec["containers"], "gateway")
    assert _env(gateway)["DEER_FLOW_EXTENSIONS_DIR"]["value"] == "/var/lib/deer-flow/extensions"

    mounts = [mount for mount in gateway["volumeMounts"] if mount["mountPath"] == "/var/lib/deer-flow/extensions"]
    assert mounts == [{"name": "home", "mountPath": "/var/lib/deer-flow/extensions", "subPath": "deer-flow/extensions"}]

    # The directory follows the home volume: persistent only when the home
    # claim is, because there is no second claim for it to live on.
    volumes = {item["name"]: item for item in pod_spec["volumes"]}
    if persistence_enabled:
        assert volumes["home"]["persistentVolumeClaim"]["claimName"].endswith("-home")
    else:
        assert volumes["home"]["emptyDir"] == {}


def test_default_workspace_pvc_is_kept_on_uninstall() -> None:
    pvc = _by_kind(_render_chart(), "PersistentVolumeClaim", "-home")
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"


# --- test_helm_image_pull_secrets ---

ALL_WORKLOADS = ("provisioner.enabled=true", "postgresql.enabled=true", "redis.enabled=true")


def _workloads(documents: list[dict]) -> dict[str, dict]:
    return {document["metadata"]["name"]: document["spec"]["template"]["spec"] for document in documents if document.get("kind") in {"Deployment", "StatefulSet"}}


def test_every_workload_uses_configured_pull_secrets() -> None:
    workloads = _workloads(_render_chart(*ALL_WORKLOADS, "image.pullSecrets[0].name=registry-credentials"))
    assert any(name.endswith("-nginx") for name in workloads)
    missing = sorted(name for name, pod in workloads.items() if pod.get("imagePullSecrets") != [{"name": "registry-credentials"}])
    assert missing == []


def test_no_workload_sets_pull_secrets_by_default() -> None:
    workloads = _workloads(_render_chart(*ALL_WORKLOADS))
    assert [name for name, pod in workloads.items() if "imagePullSecrets" in pod] == []


def _skills_volume(*settings: str) -> dict:
    gateway = _by_kind(_render_chart(*settings), "Deployment", "-gateway")
    return next(volume for volume in gateway["spec"]["template"]["spec"]["volumes"] if volume["name"] == "skills")


def test_skills_config_map_mounts_flat_without_items() -> None:
    assert _skills_volume("skills.configMap=platform-skills") == {"name": "skills", "configMap": {"name": "platform-skills"}}


def test_skills_config_map_items_lay_out_skill_directories() -> None:
    """ConfigMap keys cannot contain "/", so only items can place files under public/<name>/."""
    volume = _skills_volume(
        "skills.configMap=platform-skills",
        "skills.configMapItems[0].key=tools.SKILL.md",
        "skills.configMapItems[0].path=public/tools/SKILL.md",
        "skills.configMapItems[1].key=tools.helper.py",
        "skills.configMapItems[1].path=public/tools/helper.py",
    )
    assert volume["configMap"] == {
        "name": "platform-skills",
        "items": [{"key": "tools.SKILL.md", "path": "public/tools/SKILL.md"}, {"key": "tools.helper.py", "path": "public/tools/helper.py"}],
    }


# --- test_helm_init_containers ---


def _init_containers(*settings: str) -> list[dict]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is unavailable")
    command = [helm, "template", "deer-flow", str(CHART)]
    for setting in settings:
        command.extend(["--set", setting])
    rendered = subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8").stdout
    gateways = [document for document in yaml.safe_load_all(rendered) if isinstance(document, dict) and document.get("kind") == "Deployment" and document["metadata"]["name"].endswith("-gateway")]
    assert len(gateways) == 1
    init_containers = gateways[0]["spec"]["template"]["spec"]["initContainers"]
    assert [container["name"] for container in init_containers] == ["init-home", "init-extensions"]
    return init_containers


def test_init_containers_keep_busybox_with_requests_and_limits_by_default() -> None:
    for container in _init_containers():
        assert container["image"] == "busybox:1.36"
        assert set(container["resources"]) == {"requests", "limits"}
        assert set(container["resources"]["limits"]) == {"cpu", "memory"}


def test_init_containers_use_configured_image_and_resources() -> None:
    for container in _init_containers(
        "gateway.initContainers.image.repository=registry.example.com/mirror/busybox",
        "gateway.initContainers.image.tag=1.36.1",
        "gateway.initContainers.resources.limits.memory=32Mi",
    ):
        assert container["image"] == "registry.example.com/mirror/busybox:1.36.1"
        assert container["resources"]["limits"]["memory"] == "32Mi"


# --- test_helm_memory_retrieval_index ---

CONFIG_EXAMPLE = REPO_ROOT / "config.example.yaml"


INDEX_PATH = "/var/lib/deerflow/memory-index"


VOLUME_NAME = "memory-index"


def _gateway_pod(documents: list[dict]) -> dict:
    return _by_kind(documents, "Deployment", "-gateway")["spec"]["template"]["spec"]


def test_default_config_points_deermem_at_the_pod_local_index() -> None:
    memory = _rendered_config()["memory"]
    assert memory["backend_config"]["retrieval_index_path"] == INDEX_PATH
    assert "storage_path" not in memory, "the legacy file-style key was dropped with a warning at every Gateway start"
    assert "storage_path" not in memory["backend_config"], "canonical memory stays at the default root on the home volume"


def test_gateway_template_mounts_an_empty_dir_at_the_index_path() -> None:
    template = GATEWAY_TEMPLATE.read_text(encoding="utf-8")
    assert re.search(rf"- name: {VOLUME_NAME}\n\s+mountPath: {re.escape(INDEX_PATH)}\n", template), "the gateway container must mount the index volume at the configured path"
    assert re.search(rf"- name: {VOLUME_NAME}\n\s+emptyDir: \{{\}}", template), "the index is rebuildable derived data, so a Pod-local emptyDir is enough"


def test_chart_config_version_tracks_the_example() -> None:
    example = yaml.safe_load(CONFIG_EXAMPLE.read_text(encoding="utf-8"))["config_version"]
    chart = _rendered_config()["config_version"]
    assert chart >= example, "scripts/check_config_version.sh fails the chart build when it lags"
    readme_versions = {int(value) for value in re.findall(r"^\s+config_version:\s+(\d+)$", README.read_text(encoding="utf-8"), flags=re.MULTILINE)}
    assert readme_versions == {chart}, "the README's config example must show the chart's version"


def test_operator_notes_document_the_pod_local_index() -> None:
    for path in (VALUES, README, NOTES):
        text = path.read_text(encoding="utf-8")
        assert "retrieval_index_path" in text, path.name
        assert INDEX_PATH in text, path.name


def test_rendered_gateway_pod_keeps_the_retrieval_index_on_an_empty_dir() -> None:
    documents = _render_chart("gateway.replicas=2")
    pod = _gateway_pod(documents)
    gateway = next(container for container in pod["containers"] if container["name"] == "gateway")
    mount = next(item for item in gateway["volumeMounts"] if item["name"] == VOLUME_NAME)
    assert mount["mountPath"] == INDEX_PATH
    assert "subPath" not in mount
    volume = next(item for item in pod["volumes"] if item["name"] == VOLUME_NAME)
    assert volume == {"name": VOLUME_NAME, "emptyDir": {}}
    assert pod["securityContext"]["fsGroup"] == 1000, "the emptyDir is group-writable for the non-root gateway user"


def test_rendered_config_map_carries_the_index_path() -> None:
    documents = _render_chart()
    config = yaml.safe_load(_by_kind(documents, "ConfigMap", "-config")["data"]["config.yaml"])
    assert config["memory"]["backend_config"]["retrieval_index_path"] == INDEX_PATH
    assert "storage_path" not in config["memory"]


# --- test_helm_multi_replica_prereqs ---


def _has_kind(documents: list[dict], kind: str) -> bool:
    return any(document.get("kind") == kind for document in documents)


def test_default_config_enables_the_multi_replica_prerequisites() -> None:
    config = _rendered_config()
    assert config["database"]["backend"] == "postgres"
    assert config["checkpointer"]["type"] == "postgres"
    assert config["stream_bridge"]["type"] == "redis"
    assert config["run_ownership"]["heartbeat_enabled"] is True, "without a lease every peer run is reclaimed as an orphan on Pod start"
    assert config["run_events"]["backend"] == "db", "memory run events are process-local"


def test_default_replica_count_stays_conservative_with_a_rollout_budget() -> None:
    values = _values()
    gateway = values["gateway"]
    assert gateway["replicas"] == 1
    assert gateway["multiInstance"] is None, "derived from replicas unless the operator declares it"
    assert gateway["strategy"]["type"] == "RollingUpdate"
    assert gateway["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    assert gateway["strategy"]["rollingUpdate"]["maxSurge"] == 1
    assert gateway["podDisruptionBudget"]["enabled"] is True
    assert gateway["podDisruptionBudget"]["minAvailable"] == 1
    assert values["existingAppSecret"] == ""


def test_termination_grace_period_covers_the_shutdown_work() -> None:
    gateway = _values()["gateway"]
    required = gateway["preStopSleepSeconds"] + gateway["uvicornGracefulShutdownSeconds"] + lifespan_shutdown_seconds()
    assert gateway["terminationGracePeriodSeconds"] > required, f"grace period must exceed {required}s of shutdown work"


def test_app_secret_template_preserves_the_jwt_secret_across_upgrades() -> None:
    """``helm template`` never sees ``lookup`` results, so pin the preservation in the source."""
    template = APP_SECRET_TEMPLATE.read_text(encoding="utf-8")
    assert 'index $prev.data "AUTH_JWT_SECRET"' in template, "must survive upgrades like the other app secrets"
    assert "AUTH_JWT_SECRET: {{ $jwtSecret | quote }}" in template


def test_readme_documents_the_multi_instance_knobs() -> None:
    readme = README.read_text(encoding="utf-8")
    assert re.search(r"do not raise\s+`gateway\.replicas` past 1", readme) is None
    for needle in ("DEER_FLOW_MULTI_INSTANCE", "AUTH_JWT_SECRET", "gateway.multiInstance", "existingAppSecret", ".jwt_secret"):
        assert needle in readme, needle


@pytest.mark.parametrize("replicas", [1, 2, 3])
def test_rendered_declaration_follows_the_replica_count(replicas: int) -> None:
    values = _values()["gateway"]
    documents = _render_chart(f"gateway.replicas={replicas}")
    gateway = _container(documents, "-gateway", "gateway")
    multi_instance = replicas > 1

    assert _env(gateway)["DEER_FLOW_MULTI_INSTANCE"]["value"] == str(multi_instance).lower()
    jwt = _secret_ref(gateway, "AUTH_JWT_SECRET")
    assert jwt["name"].endswith("-app")
    assert jwt["key"] == "AUTH_JWT_SECRET"
    assert jwt["optional"] is (not multi_instance), "the shared key is required once Pods could race to write .jwt_secret"
    assert f"--timeout-graceful-shutdown {values['uvicornGracefulShutdownSeconds']}" in " ".join(gateway["args"])

    assert _has_kind(documents, "PodDisruptionBudget") is multi_instance
    if multi_instance:
        assert _by_kind(documents, "PodDisruptionBudget", "-gateway")["spec"]["minAvailable"] == values["podDisruptionBudget"]["minAvailable"]

    deployment = _by_kind(documents, "Deployment", "-gateway")
    assert deployment["spec"]["strategy"] == values["strategy"]
    assert deployment["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == values["terminationGracePeriodSeconds"]


def test_explicit_multi_instance_declaration_wins_over_the_replica_count() -> None:
    """kubectl scale and HPAs change the count without a Helm upgrade, so the operator declares it."""
    documents = _render_chart("gateway.replicas=1", "gateway.multiInstance=true")
    gateway = _container(documents, "-gateway", "gateway")
    assert _env(gateway)["DEER_FLOW_MULTI_INSTANCE"]["value"] == "true"
    assert _secret_ref(gateway, "AUTH_JWT_SECRET")["optional"] is False
    assert _has_kind(documents, "PodDisruptionBudget")


def test_pdb_can_be_disabled_and_a_zero_graceful_shutdown_is_honored() -> None:
    documents = _render_chart("gateway.replicas=2", "gateway.podDisruptionBudget.enabled=false", "gateway.uvicornGracefulShutdownSeconds=0")
    assert not _has_kind(documents, "PodDisruptionBudget")
    assert "--timeout-graceful-shutdown 0" in " ".join(_container(documents, "-gateway", "gateway")["args"])


def test_existing_app_secret_is_honored_by_every_consumer() -> None:
    """The helper used to ignore the value, so Pods referenced a Secret the chart no longer rendered."""
    documents = _render_chart("existingAppSecret=my-app-secret", "gateway.replicas=2")
    assert not any(document.get("kind") == "Secret" and document["metadata"]["name"].endswith("-app") for document in documents)
    gateway = _container(documents, "-gateway", "gateway")
    assert _secret_ref(gateway, "DEER_FLOW_INTERNAL_AUTH_TOKEN")["name"] == "my-app-secret"
    assert _secret_ref(gateway, "AUTH_JWT_SECRET")["name"] == "my-app-secret"
    frontend = _container(documents, "-frontend", "frontend")
    assert _secret_ref(frontend, "BETTER_AUTH_SECRET")["name"] == "my-app-secret"


def test_rendered_app_secret_carries_the_jwt_secret() -> None:
    documents = _render_chart()
    secret = _by_kind(documents, "Secret", "-app")
    assert secret["stringData"]["AUTH_JWT_SECRET"]


# --- test_helm_provisioner_api_key ---

ENV_NAME = "PROVISIONER_API_KEY"


SHELL_DEFAULT = 'export PROVISIONER_API_KEY="${PROVISIONER_API_KEY:-}" && '


def test_default_config_references_the_provisioner_api_key() -> None:
    """The provisioner is on by default, so the gateway must present the key it was given."""
    values = _values()
    assert values["provisioner"]["enabled"] is True
    sandbox = _rendered_config()["sandbox"]
    assert sandbox["provisioner_url"] == "http://provisioner:8002"
    assert sandbox["provisioner_api_key"] == f"${ENV_NAME}", "the harness resolves $VAR from the gateway env"


def test_app_secret_template_preserves_the_provisioner_api_key_across_upgrades() -> None:
    """``helm template`` never sees ``lookup`` results, so pin the preservation in the source."""
    template = APP_SECRET_TEMPLATE.read_text(encoding="utf-8")
    assert f'index $prev.data "{ENV_NAME}"' in template, "a rotated key on upgrade would desynchronize the two Pods mid-rollout"
    assert f"{ENV_NAME}: {{{{ $provisionerKey | quote }}}}" in template


def test_docs_mention_the_provisioner_api_key() -> None:
    assert ENV_NAME in README.read_text(encoding="utf-8")
    assert ENV_NAME in NOTES.read_text(encoding="utf-8")
    assert "provisioner_api_key: $PROVISIONER_API_KEY" in README.read_text(encoding="utf-8"), "the README config example replaces the chart default wholesale"


def test_rendered_app_secret_carries_the_provisioner_api_key() -> None:
    secret = _by_kind(_render_chart(), "Secret", "-app")
    assert secret["stringData"][ENV_NAME]


def test_both_pods_read_the_key_from_the_same_app_secret() -> None:
    documents = _render_chart()
    provisioner = _secret_ref(_container(documents, "-provisioner", "provisioner"), ENV_NAME)
    gateway = _secret_ref(_container(documents, "-gateway", "gateway"), ENV_NAME)
    assert provisioner["name"].endswith("-app")
    assert provisioner["key"] == ENV_NAME
    assert provisioner.get("optional", False) is False, "a provisioner without the key rejects every request"
    assert gateway["name"] == provisioner["name"], "the middleware compares the two values byte for byte"
    assert gateway["key"] == ENV_NAME
    assert gateway.get("optional", False) is False, "the default config references $PROVISIONER_API_KEY and the harness fails on an unset variable"


def test_existing_app_secret_is_honored_by_the_provisioner() -> None:
    documents = _render_chart("existingAppSecret=my-app-secret")
    assert not any(document.get("kind") == "Secret" and document["metadata"]["name"].endswith("-app") for document in documents)
    assert _secret_ref(_container(documents, "-provisioner", "provisioner"), ENV_NAME)["name"] == "my-app-secret"
    assert _secret_ref(_container(documents, "-gateway", "gateway"), ENV_NAME)["name"] == "my-app-secret"


def test_harness_needs_the_variable_set_but_accepts_an_empty_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pins the contract the gateway Deployment relies on when the bundled provisioner is disabled."""
    reference = {"sandbox": {"provisioner_api_key": f"${ENV_NAME}"}}
    monkeypatch.delenv(ENV_NAME, raising=False)
    with pytest.raises(ValueError, match=ENV_NAME):
        AppConfig.resolve_env_variables(reference)
    monkeypatch.setenv(ENV_NAME, "")
    assert AppConfig.resolve_env_variables(reference) == {"sandbox": {"provisioner_api_key": ""}}


@pytest.mark.parametrize("external", [None, "external-provisioner-key"])
def test_shell_default_sets_the_variable_only_when_nothing_else_did(external: str | None) -> None:
    """Pins the start-command prefix from the template source: it must leave an envFrom-supplied key
    alone and turn an unset variable into "" (the only value the harness accepts short of a real key)."""
    prefix = re.search(r"\}\}(export PROVISIONER_API_KEY=.*?&& )\{\{ end \}\}cd backend", GATEWAY_TEMPLATE.read_text(encoding="utf-8"))
    assert prefix is not None and prefix.group(1) == SHELL_DEFAULT
    env = {"PATH": "/usr/bin:/bin"} | ({ENV_NAME: external} if external else {})
    result = subprocess.run([require_posix_sh(), "-c", prefix.group(1) + f"printenv {ENV_NAME}"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, "the variable must be set in every case"
    assert result.stdout == f"{external or ''}\n"


def test_default_start_command_carries_no_shell_default() -> None:
    """With the bundled provisioner the key is injected and required; the start command stays as it was."""
    gateway = _container(_render_chart(), "-gateway", "gateway")
    assert not " ".join(gateway["args"]).startswith("export")


def test_gateway_key_is_omitted_when_an_external_key_is_supplied() -> None:
    """An explicit env entry wins over envFrom, so rendering it would override the key an operator
    supplies through ``secrets`` for an external provisioner with the generated, unrelated value."""
    documents = _render_chart("provisioner.enabled=false", "secrets.PROVISIONER_API_KEY=external-provisioner-key")
    assert not any(document.get("kind") == "Deployment" and document["metadata"]["name"].endswith("-provisioner") for document in documents)
    gateway = _container(documents, "-gateway", "gateway")
    assert ENV_NAME not in _env(gateway)
    assert any(source["secretRef"]["name"].endswith("-provider") for source in gateway["envFrom"]), "the external key still arrives through the provider Secret"
    assert _by_kind(documents, "Secret", "-provider")["stringData"][ENV_NAME] == "external-provisioner-key"
    assert " ".join(gateway["args"]).startswith(SHELL_DEFAULT), "the shell default keeps the supplied key"


def test_user_managed_provider_secret_without_the_key_still_boots_the_gateway() -> None:
    """``existingSecret`` is a generic provider Secret that often holds only model keys; the chart
    cannot see inside it, so it must neither override a key it carries nor leave the variable unset."""
    gateway = _container(_render_chart("provisioner.enabled=false", "existingSecret=my-provider-secret"), "-gateway", "gateway")
    assert ENV_NAME not in _env(gateway)
    assert [source["secretRef"]["name"] for source in gateway["envFrom"]] == ["my-provider-secret"]
    assert " ".join(gateway["args"]).startswith(SHELL_DEFAULT)


def test_disabled_provisioner_without_any_key_still_boots_the_gateway() -> None:
    """The default config still references $PROVISIONER_API_KEY; an unset variable would stop the gateway
    from starting at all, where the chart used to boot it and only fail sandbox calls at use time."""
    gateway = _container(_render_chart("provisioner.enabled=false"), "-gateway", "gateway")
    assert ENV_NAME not in _env(gateway)
    assert "envFrom" not in gateway
    assert " ".join(gateway["args"]).startswith(SHELL_DEFAULT)


# --- test_helm_provisioner_lark_cli_images ---

INIT_IMAGE = "registry.example.com/deer-flow/lark-cli-init:v1.0.65"


BROKER_IMAGE = "registry.example.com/deer-flow/lark-cli-broker:v1.0.65"


LARK_CLI_ENV_VARS = ("LARK_CLI_INIT_IMAGE", "LARK_CLI_BROKER_IMAGE")


def _provisioner_env(documents: list[dict]) -> dict[str, dict]:
    deployment = next(document for document in documents if document.get("kind") == "Deployment" and document["metadata"]["name"].endswith("-provisioner"))
    container = next(item for item in deployment["spec"]["template"]["spec"]["containers"] if item["name"] == "provisioner")
    return {item["name"]: item for item in container.get("env", [])}


def test_values_declare_both_lark_cli_image_keys_as_empty() -> None:
    provisioner = yaml.safe_load(VALUES.read_text(encoding="utf-8"))["provisioner"]
    assert provisioner["larkCliInitImage"] == ""
    assert provisioner["larkCliBrokerImage"] == ""


def test_default_chart_omits_both_lark_cli_image_env_vars() -> None:
    env = _provisioner_env(_render_chart())
    # The provisioner keys off ``bool(env)``, so the chart must omit the variable
    # rather than inject an empty string: an empty value would still be "off",
    # but only absence keeps the rendered Pod byte-identical to a chart that
    # never knew about lark-cli.
    for name in LARK_CLI_ENV_VARS:
        assert name not in env


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ((f"provisioner.larkCliInitImage={INIT_IMAGE}",), {"LARK_CLI_INIT_IMAGE": INIT_IMAGE}),
        ((f"provisioner.larkCliBrokerImage={BROKER_IMAGE}",), {"LARK_CLI_BROKER_IMAGE": BROKER_IMAGE}),
        (
            (
                f"provisioner.larkCliInitImage={INIT_IMAGE}",
                f"provisioner.larkCliBrokerImage={BROKER_IMAGE}",
            ),
            {"LARK_CLI_INIT_IMAGE": INIT_IMAGE, "LARK_CLI_BROKER_IMAGE": BROKER_IMAGE},
        ),
    ],
)
def test_rendered_provisioner_env_carries_lark_cli_images(settings: tuple[str, ...], expected: dict[str, str]) -> None:
    env = _provisioner_env(_render_chart(*settings))
    for name, value in expected.items():
        assert env[name]["value"] == value
    for name in LARK_CLI_ENV_VARS:
        if name not in expected:
            assert name not in env


def test_explicitly_empty_lark_cli_images_stay_omitted() -> None:
    env = _provisioner_env(
        _render_chart("provisioner.larkCliInitImage=", "provisioner.larkCliBrokerImage="),
    )
    for name in LARK_CLI_ENV_VARS:
        assert name not in env


# --- test_helm_redis_existing_secret ---

PASSWORD = "p a$$'\"@:/?#%[]*"


def _run_command(command: list[str], tmp_path: Path, password: str | None) -> list[str]:
    """Execute the rendered shell with argv-recording Redis executables."""
    assert command[:2] == ["sh", "-c"]
    for name in ("redis-server", "redis-cli"):
        executable = tmp_path / name
        executable.write_text(f"#!/bin/sh\nprintf '%s\\0' {name} \"$@\"\n", encoding="utf-8", newline="\n")
        executable.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if key != "REDIS_PASSWORD"}
    if password is not None:
        env["REDIS_PASSWORD"] = password
    # cd accepts native checkout paths in Git Bash, and pwd supplies its PATH form.
    script = 'PATH="$(cd "$1" && pwd):$PATH"; export PATH; ' + command[2]
    result = subprocess.run([require_posix_sh(), "-c", script, "_", tmp_path.as_posix()], env=env, check=True, capture_output=True, text=True, encoding="utf-8")
    return result.stdout.rstrip("\0").split("\0")


@pytest.mark.parametrize("password", ["", PASSWORD])
def test_chart_managed_redis_credentials_match_the_gateway(password: str, tmp_path: Path) -> None:
    documents = _render_chart(f"redis.auth.password={password}")
    redis = _container(documents, "redis")
    gateway_ref = _secret_ref(_container(documents, "gateway"), "DEER_FLOW_STREAM_BRIDGE_REDIS_URL")
    secret = next(document for document in documents if document.get("kind") == "Secret" and document["metadata"]["name"] == gateway_ref["name"])
    url = urlsplit(secret["stringData"][gateway_ref["key"]])
    assert unquote(url.password or "") == password
    assert url.hostname == gateway_ref["name"]
    if password:
        assert secret["stringData"]["redis-password"] == password
        assert _secret_ref(redis, "REDIS_PASSWORD") == {"name": gateway_ref["name"], "key": "redis-password"}
    else:
        assert "redis-password" not in secret["stringData"]
        assert "env" not in redis
    expected_auth = ["--requirepass", password] if password else []
    assert _run_command(redis["command"] + redis["args"], tmp_path, password or None) == ["redis-server", "--appendonly", "yes", *expected_auth]
    for probe in ("readinessProbe", "livenessProbe"):
        expected_auth = ["--no-auth-warning", "-a", password] if password else []
        assert _run_command(redis[probe]["exec"]["command"], tmp_path, password or None) == ["redis-cli", *expected_auth, "ping"]


@pytest.mark.parametrize("password", [None, "", PASSWORD])
@pytest.mark.parametrize("ignored_password", ["", "ignored-values-password"])
def test_bundled_redis_uses_optional_existing_secret_password(password: str | None, ignored_password: str, tmp_path: Path) -> None:
    documents = _render_chart("redis.existingSecret=managed-redis", f"redis.auth.password={ignored_password}")
    redis = _container(documents, "redis")
    assert _secret_ref(redis, "REDIS_PASSWORD") == {"name": "managed-redis", "key": "redis-password", "optional": True}
    assert _secret_ref(_container(documents, "gateway"), "DEER_FLOW_STREAM_BRIDGE_REDIS_URL") == {"name": "managed-redis", "key": "redis-url"}
    assert not any(document.get("kind") == "Secret" and document["metadata"]["name"].endswith("-redis") for document in documents)
    if ignored_password:
        # The stale value must not leak into the manifest: it is the only input
        # here that a template edit could accidentally start rendering.
        assert ignored_password not in yaml.safe_dump(documents)
    expected_auth = ["--requirepass", password] if password else []
    assert _run_command(redis["command"] + redis["args"], tmp_path, password) == ["redis-server", "--appendonly", "yes", *expected_auth]
    for probe in ("readinessProbe", "livenessProbe"):
        argv = _run_command(redis[probe]["exec"]["command"], tmp_path, password)
        assert argv == ["redis-cli", *(["--no-auth-warning", "-a", password] if password else []), "ping"]


@pytest.mark.parametrize(
    "settings",
    [
        ("redis.existingSecret=false",),
        ("redis.external.existingSecret=false", "redis.existingSecret=false"),
    ],
    ids=["existing-secret-false", "both-secrets-false"],
)
def test_falsy_existing_secret_still_uses_the_chart_managed_secret(settings: tuple[str, ...]) -> None:
    # `false` is how people spell "not set" in values.yaml. `or` returns its
    # last operand even when falsy, so it would name the Secret `false` — and
    # nothing creates a Secret by that name, leaving both refs dangling.
    documents = _render_chart(*settings, f"redis.auth.password={PASSWORD}")
    gateway_ref = _secret_ref(_container(documents, "gateway"), "DEER_FLOW_STREAM_BRIDGE_REDIS_URL")
    redis_ref = _secret_ref(_container(documents, "redis"), "REDIS_PASSWORD")
    assert isinstance(gateway_ref["name"], str)
    assert gateway_ref == {"name": redis_ref["name"], "key": "redis-url"}
    assert redis_ref["key"] == "redis-password"
    assert any(document.get("kind") == "Secret" and document["metadata"]["name"] == gateway_ref["name"] for document in documents)


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_external_secret_precedence_is_unchanged(enabled: str) -> None:
    # The existing helper gives external.existingSecret precedence in both modes.
    documents = _render_chart(f"redis.enabled={enabled}", "redis.existingSecret=bundled-secret", "redis.external.existingSecret=external-secret")
    assert _secret_ref(_container(documents, "gateway"), "DEER_FLOW_STREAM_BRIDGE_REDIS_URL") == {"name": "external-secret", "key": "redis-url"}
    if enabled == "true":
        assert _secret_ref(_container(documents, "redis"), "REDIS_PASSWORD") == {"name": "external-secret", "key": "redis-password", "optional": True}
    else:
        assert not any(document.get("kind") == "StatefulSet" and document["metadata"]["name"].endswith("-redis") for document in documents)
    assert not any(document.get("kind") == "Secret" and document["metadata"]["name"].endswith("-redis") for document in documents)


@pytest.mark.parametrize("setting", ["redis.existingSecret=managed-external", "redis.external.redisUrl=redis://:password@managed.example:6380/1"])
def test_external_redis_does_not_deploy_a_bundled_instance(setting: str) -> None:
    documents = _render_chart("redis.enabled=false", setting)
    assert not any(document.get("kind") == "StatefulSet" and document["metadata"]["name"].endswith("-redis") for document in documents)
    ref = _secret_ref(_container(documents, "gateway"), "DEER_FLOW_STREAM_BRIDGE_REDIS_URL")
    if setting.startswith("redis.existingSecret="):
        assert ref == {"name": "managed-external", "key": "redis-url"}
    else:
        secret = next(document for document in documents if document.get("kind") == "Secret" and document["metadata"]["name"] == ref["name"])
        assert secret["stringData"] == {"redis-url": setting.split("=", 1)[1]}


# --- test_helm_nginx_service_port ---


def _render_notes(tmp_path: Path, *settings: str, release: str = "deer-flow") -> str:
    """Render ``NOTES.txt`` through Helm's engine without a cluster.

    ``helm template`` never emits notes, and ``helm install --dry-run=client``
    still asks the cluster for capabilities. Copy the chart, expose the notes
    as a regular chart file, and render them through ``tpl`` inside a
    throwaway ConfigMap so the real values, named templates, and trim markers
    all apply.
    """
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is unavailable")
    chart = tmp_path / "chart"
    shutil.copytree(CHART, chart)
    (chart / "notes-source.txt").write_text(NOTES.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    (chart / "templates" / "zz-rendered-notes.yaml").write_text(
        'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: rendered-notes\ndata:\n  notes: |\n{{ tpl (.Files.Get "notes-source.txt") . | indent 4 }}',
        encoding="utf-8",
        newline="\n",
    )
    command = [helm, "template", release, str(chart), "--namespace", "deer-flow"]
    for setting in settings:
        command.extend(["--set", setting])
    rendered = subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8").stdout
    documents = [document for document in yaml.safe_load_all(rendered) if isinstance(document, dict)]
    notes = next(document for document in documents if document.get("kind") == "ConfigMap" and document["metadata"]["name"] == "rendered-notes")
    return notes["data"]["notes"]


@pytest.mark.parametrize("port", [2026, 8080], ids=["default-port", "custom-port"])
def test_ingress_targets_the_nginx_service_named_port(port: int) -> None:
    documents = _render_chart("ingress.enabled=true", f"nginx.service.port={port}")
    service = _by_kind(documents, "Service", "nginx")
    assert service["spec"]["ports"][0]["name"] == "http"
    assert service["spec"]["ports"][0]["port"] == port

    ingress = next(document for document in documents if document.get("kind") == "Ingress")
    backend = ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
    assert backend == {"name": "nginx", "port": {"name": "http"}}, "the Ingress must follow the Service's named port, not a hard-coded number"


@pytest.mark.parametrize("port", [2026, 8080], ids=["default-port", "custom-port"])
def test_rendered_notes_use_the_configured_nginx_port(tmp_path: Path, port: int) -> None:
    notes = _render_notes(tmp_path, "ingress.enabled=true", f"nginx.service.port={port}")
    assert f"kubectl -n deer-flow port-forward svc/nginx {port}:{port}" in notes
    assert f"# then open http://localhost:{port}" in notes
    assert "DeerFlow has been deployed.\n\n  namespace: deer-flow\n" in notes, "the deployment banner and namespace must stay on separate lines"
    if port != 2026:
        assert "2026:2026" not in notes


# --- test_helm_computer_desktop ---
# The rendered objects are compared with docker/provisioner/desktop.py in
# test_provisioner_desktop.py; these cases cover the chart's own gates.

DESKTOP_ON = ("computerUse.desktop.enabled=true", "computerUse.desktop.image=registry.example.com/desktop:1.0")


def _helm_failure(*settings: str) -> str:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is unavailable")
    command = [helm, "template", RELEASE, str(CHART)]
    for setting in settings:
        command.extend(["--set", setting])
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
    assert result.returncode != 0, f"render unexpectedly succeeded for {settings}"
    return result.stderr


def _desktop_objects(documents: list[dict]) -> list[dict]:
    return [document for document in documents if document.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/component") == "computer-desktop"]


def test_computer_desktop_renders_nothing_by_default() -> None:
    assert _desktop_objects(_render_chart()) == []
    assert _values()["computerUse"]["desktop"]["image"] == "", "the chart must not default to any desktop image"


@pytest.mark.parametrize(
    ("settings", "fragment"),
    [
        (("computerUse.desktop.enabled=true",), "computerUse.desktop.image is required"),
        (DESKTOP_ON, "computerUse.desktop needs a bearer token"),
        ((*DESKTOP_ON, "secrets.OTHER=x"), "secrets.CUA_ENV_TOKEN"),
        ((*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.runAsUser=0"), "runAsUser"),
        ((*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.writablePaths={/tmp,/tmp}"), "twice"),
        ((*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.writablePaths={/dev/shm}"), "/dev/shm"),
        ((*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.writablePaths={/var/../etc}"), "normalized"),
        ((*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.networkPolicy.extraBlockedCIDRs={0.0.0.0/0}"), "extraBlockedCIDRs"),
        ((*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.networkPolicy.dns.podSelector=null"), "podSelector"),
        ((*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.networkPolicy.enabled=false"), "enabled"),
        ((*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.networkPolicy.extraBlockedCIDRs={::ffff:10.0.0.0/104}"), "IPv4-mapped"),
        ((*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.resources=null"), "requests and limits"),
    ],
)
def test_computer_desktop_render_gates(settings: tuple[str, ...], fragment: str) -> None:
    assert fragment in _helm_failure(*settings)


@pytest.mark.parametrize(
    ("settings", "expected_secret"),
    [
        (("secrets.CUA_ENV_TOKEN=x",), "deer-flow-deer-flow-provider"),
        (("existingSecret=operator-secrets",), "operator-secrets"),
        (("computerUse.desktop.token.secretName=desktop-token",), "desktop-token"),
    ],
)
def test_computer_desktop_token_follows_the_gateway_secret(settings: tuple[str, ...], expected_secret: str) -> None:
    documents = _render_chart(*DESKTOP_ON, *settings, release=RELEASE)
    desktop = _container(documents, "desktop")
    assert _secret_ref(desktop, "CUA_ENV_TOKEN") == {"name": expected_secret, "key": "CUA_ENV_TOKEN"}
    if not settings[0].startswith("computerUse."):
        gateway = _container(documents, "gateway")
        assert {"secretRef": {"name": expected_secret}} in gateway["envFrom"], "the Gateway must read the same token as computer_use.remote.token"


def test_computer_desktop_ingress_admits_only_this_releases_gateway() -> None:
    documents = _render_chart(*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", "computerUse.desktop.networkPolicy.ingressCIDRs={192.168.65.0/24}", "computerUse.desktop.service.type=NodePort", release=RELEASE)
    gateway = _by_kind(documents, "Deployment", "-gateway")
    policy = _by_kind(documents, "NetworkPolicy", "-desktop-ingress")
    (rule,) = policy["spec"]["ingress"]
    assert rule["from"] == [
        {"podSelector": {"matchLabels": gateway["spec"]["selector"]["matchLabels"]}},
        {"ipBlock": {"cidr": "192.168.65.0/24"}},
    ]
    assert rule["ports"] == [{"protocol": "TCP", "port": 3211}]
    assert _by_kind(documents, "Service", "-desktop")["spec"]["type"] == "NodePort"
    # Every desktop object is labelled for the release; no sandbox label leaks
    # in, or the provisioner's orphan sweep would delete the desktop Pod.
    desktop_pod = _by_kind(documents, "Deployment", "-desktop")["spec"]["template"]["metadata"]["labels"]
    assert desktop_pod.get("app") != "deer-flow-sandbox"
    assert {document["kind"] for document in _desktop_objects(documents)} == {"NetworkPolicy", "Service", "Deployment"}


def test_computer_desktop_root_stays_read_only_unless_explicitly_relaxed() -> None:
    # Nulling the value drops the default; it must not fall back to a writable root.
    for setting, expected in (("computerUse.desktop.readOnlyRootFilesystem=null", True), ("computerUse.desktop.readOnlyRootFilesystem=false", False)):
        documents = _render_chart(*DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x", setting, release=RELEASE)
        assert _container(documents, "desktop")["securityContext"]["readOnlyRootFilesystem"] is expected, setting


def test_rendered_notes_print_the_desktop_base_url(tmp_path: Path) -> None:
    notes = _render_notes(tmp_path, *DESKTOP_ON, "secrets.CUA_ENV_TOKEN=x")
    assert "base_url: http://deer-flow-deer-flow-desktop.deer-flow.svc.cluster.local:3211" in notes
    assert "does not load" not in notes
    assert "base_url: http://" not in _render_notes(tmp_path / "off")
    # A separate token Secret is not in the Gateway's envFrom; the notes say so.
    separate = _render_notes(tmp_path / "separate", *DESKTOP_ON, "computerUse.desktop.token.secretName=desktop-token")
    assert "desktop-token" in separate and "does not load" in separate


# --- Published backend images (container.yaml / nightly.yaml) ---

# The published backend images and the extras baked into them (#8311).
# container.yaml builds the release image and nightly.yaml the nightly image
# the nightly chart selects by default; both pass ``UV_EXTRAS`` to
# backend/Dockerfile, whose locked ``uv sync --extra`` fails at image build
# time on an extra backend/pyproject.toml does not define. No PR workflow
# builds that image, so these checks are the PR-time guard.
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
BACKEND_PYPROJECT = REPO_ROOT / "backend" / "pyproject.toml"
BACKEND_DOCKERFILE = "backend/Dockerfile"
# Shared Postgres persistence for multi-replica deployments, and the
# OpenSandbox provider SDK so the chart can select OpenSandboxProvider.
PUBLISHED_BACKEND_EXTRAS = {"postgres", "opensandbox"}


def _split_uv_extras(value: str) -> set[str]:
    # backend/Dockerfile accepts commas or whitespace between extras.
    return {extra for extra in re.split(r"[,\s]+", value) if extra}


def _uv_extras(build_args: str | None, where: str) -> set[str]:
    matches = re.findall(r"^\s*UV_EXTRAS=(.*?)\s*$", build_args or "", re.MULTILINE)
    assert len(matches) == 1, f"{where}: expected one UV_EXTRAS build arg, found {matches!r}"
    return _split_uv_extras(matches[0])


def _workflow_jobs(name: str) -> dict:
    jobs = (yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8")) or {}).get("jobs")
    assert isinstance(jobs, dict), f"{name} defines no jobs"
    return jobs


def _release_backend_extras() -> set[str]:
    steps = _workflow_jobs("container.yaml")["backend-container"]["steps"]
    builds = [step for step in steps if (step.get("with") or {}).get("file") == BACKEND_DOCKERFILE]
    assert len(builds) == 1, f"container.yaml: expected one {BACKEND_DOCKERFILE} build step, found {len(builds)}"
    return _uv_extras(builds[0]["with"].get("build-args", ""), "container.yaml backend-container")


def _nightly_backend_extras() -> set[str]:
    job = _workflow_jobs("nightly.yaml")["build-images"]
    builds = [entry for entry in job["strategy"]["matrix"]["include"] if entry.get("file") == BACKEND_DOCKERFILE]
    assert len(builds) == 1, f"nightly.yaml: expected one {BACKEND_DOCKERFILE} matrix entry, found {len(builds)}"
    # The matrix value counts only if the build step still passes it on.
    pushes = [step for step in job["steps"] if (step.get("with") or {}).get("file") == "${{ matrix.file }}"]
    assert len(pushes) == 1, f"nightly.yaml: expected one build step for the matrix file, found {len(pushes)}"
    assert "${{ matrix.build-args }}" in pushes[0]["with"].get("build-args", ""), "nightly.yaml's build step no longer passes the matrix build-args"
    return _uv_extras(builds[0].get("build-args", ""), "nightly.yaml build-images")


def test_release_backend_image_bakes_the_required_extras() -> None:
    assert PUBLISHED_BACKEND_EXTRAS <= _release_backend_extras(), f"container.yaml's backend UV_EXTRAS must include {sorted(PUBLISHED_BACKEND_EXTRAS)}"


def test_nightly_backend_image_bakes_the_release_extras() -> None:
    assert _nightly_backend_extras() == _release_backend_extras(), "nightly.yaml's backend UV_EXTRAS differs from container.yaml's: the nightly chart would miss (or add) optional SDKs the release image has"


def test_published_backend_extras_are_defined_by_the_backend_project() -> None:
    # The #8311 failure: an extra the image build asks for, which the backend project does not re-export.
    defined = set(tomllib.loads(BACKEND_PYPROJECT.read_text(encoding="utf-8"))["project"]["optional-dependencies"])
    missing = (_release_backend_extras() | _nightly_backend_extras()) - defined
    assert not missing, f"backend/pyproject.toml does not define {sorted(missing)}: the image build's uv sync --extra would fail at release time"


def test_readme_build_example_matches_the_published_backend_extras() -> None:
    builds = [line for line in README.read_text(encoding="utf-8").splitlines() if "docker build" in line and f"-f {BACKEND_DOCKERFILE}" in line]
    assert len(builds) == 1, f"{README}: expected one backend docker build example, found {builds!r}"
    # The README uses the comma form, optionally quoted.
    extras = re.search(r"UV_EXTRAS=[\"']?([^\s\"']+)", builds[0])
    assert extras is not None, f"{README}: the backend build example sets no UV_EXTRAS"
    assert _split_uv_extras(extras.group(1)) == _release_backend_extras(), "deploy/helm/deer-flow/README.md's backend build example must use the published image's UV_EXTRAS"
