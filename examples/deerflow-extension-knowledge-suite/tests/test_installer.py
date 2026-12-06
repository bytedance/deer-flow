"""The one-command wrapper never silently changes legacy plugins."""

import json
import os
import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "key,value",
    [
        ("name", "knowledge-platform"),
        ("package", "DEERFLOW_Extension_WeKnora"),
        ("entry_point", "deerflow_extension_knowledge_center:install"),
    ],
)
def test_enabled_legacy_identity_is_rejected(installer, monkeypatch, key, value):
    args, logfile, sql_input = installer
    record = dict(name="unrelated", package="-", entry_point="other:install", enabled=True)
    record[key] = value
    monkeypatch.setenv("INVENTORY", json.dumps([record]))
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode == 2 and "Disable the enabled legacy knowledge entries" in result.stderr
    assert logfile.read_text().splitlines() == ["run --frozen --no-group extensions deerflow extensions list --json"]
    assert not sql_input.exists()

    record["enabled"] = False
    monkeypatch.setenv("INVENTORY", json.dumps([record]))
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert logfile.read_text().splitlines()[-1].endswith("--yes --required")
    assert not sql_input.exists()


@pytest.mark.parametrize("inventory", ['[{"enabled": true}]', "{}", "not-json"])
def test_bad_inventory_fails_closed(installer, monkeypatch, inventory):
    args, logfile, sql_input = installer
    monkeypatch.setenv("INVENTORY", inventory)
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode == 2 and "Cannot verify configured extensions" in result.stderr
    assert logfile.read_text().splitlines() == ["run --frozen --no-group extensions deerflow extensions list --json"]
    assert not sql_input.exists()


@pytest.fixture
def installer(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("installer requires Bash")
    root = Path(__file__).resolve().parents[1]
    original = root / "install.sh"
    if not original.exists():
        original = Path("/suite-installer/install.sh")
    example = tmp_path / "examples" / "knowledge-suite"
    example.mkdir(parents=True)
    shutil.copyfile(original, example / "install.sh")
    migrations = Path("deerflow_extension_knowledge_suite/platform/migrations")
    (example / migrations).mkdir(parents=True)
    for name in ("001_initial.sql", "seed-weknora-connection.sql", "replace-weknora-connection.sql"):
        source = root / migrations / name
        if not source.is_file():
            source = resources.files("deerflow_extension_knowledge_suite").joinpath("platform", "migrations", name)
        (example / migrations / name).write_bytes(source.read_bytes())
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "pyproject.toml").touch()
    (backend / "uv.lock").touch()
    fake = tmp_path / "bin"
    fake.mkdir()
    uv = fake / "uv"
    uv.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$CALLS"
case "$*" in
  *'list --json') printf '%s\\n' "$INVENTORY" ;;
  *'install '*) exit "${INSTALL_STATUS:-0}" ;;
esac
""")
    uv.chmod(0o755)
    for name in ("psql", "docker"):
        tool = fake / name
        tool.write_text("""#!/bin/sh
printf '%s %s\\n' "${0##*/}" "$*" >> "$CALLS"
if [ "$1" = compose ]; then
    cat >/dev/null
    printf '%s\\n' "$COMPOSE_OUTPUT"
    exit 0
fi
cat >> "$SQL_INPUT"
exit "${SQL_STATUS:-0}"
""")
        tool.chmod(0o755)
    logfile = tmp_path / "calls"
    sql_input = tmp_path / "sql-input"
    monkeypatch.setenv("PATH", str(fake) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_DATABASE_URL", "postgresql://app@runtime.invalid/example")
    monkeypatch.setenv("CALLS", str(logfile))
    monkeypatch.setenv("SQL_INPUT", str(sql_input))
    monkeypatch.setenv("INVENTORY", "[]")
    monkeypatch.setenv("PGDATABASE", "example")
    monkeypatch.setenv("PGUSER", "migration_owner")
    monkeypatch.setenv("PGHOST", "postgres.example")
    monkeypatch.setenv("PGPASSWORD", "test_secret_never_in_argv")
    monkeypatch.delenv("SQL_STATUS", raising=False)
    monkeypatch.delenv("INSTALL_STATUS", raising=False)
    for name in ("WEKNORA_TENANT_ID", "WEKNORA_BASE_URL", "WEKNORA_USER_KEY", "WEKNORA_ADMIN_KEY"):
        monkeypatch.delenv(name, raising=False)
    return ["bash", str(example / "install.sh")], logfile, sql_input


def test_wrapper_delegates_to_manager_without_services_or_legacy_mutation(installer, monkeypatch):
    args, logfile, sql_input = installer
    subprocess.run(args, check=True)
    lines = logfile.read_text().splitlines()
    assert lines == [
        "run --frozen --no-group extensions deerflow extensions list --json",
        f"run --frozen --no-group extensions deerflow extensions install {Path(args[1]).parent} --yes --required",
    ]
    assert not sql_input.exists()
    logfile.unlink()
    monkeypatch.setenv("INVENTORY", json.dumps([{"name": "weknora", "package": "-", "entry_point": "weknora:install", "enabled": True}]))
    assert subprocess.run(args, check=False).returncode == 2
    assert logfile.read_text().splitlines() == [lines[0]]
    assert not sql_input.exists()


@pytest.mark.parametrize("docker", [False, True], ids=["native", "docker"])
def test_opt_in_runs_only_first_migration_before_installing_extension(installer, monkeypatch, docker):
    args, logfile, sql_input = installer
    flags = ["--init-db"]
    if docker:
        monkeypatch.delenv("PGHOST")
        flags += ["--postgres-container", "named-postgres"]
    result = subprocess.run(args + flags, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    inventory, migrate, install = logfile.read_text().splitlines()
    assert inventory.endswith("extensions list --json")
    assert migrate.startswith("docker exec -i named-postgres psql " if docker else "psql ")
    expected_host = "/var/run/postgresql" if docker else "postgres.example"
    assert f"--host={expected_host}" in migrate
    assert "--dbname=example" in migrate and "--username=migration_owner" in migrate
    assert "--single-transaction" in migrate and "--set=ON_ERROR_STOP=1" in migrate
    assert "--no-password" in migrate and "test_secret_never_in_argv" not in migrate
    assert install.endswith("--yes --required")
    sql = sql_input.read_text()
    assert "CREATE TABLE IF NOT EXISTS knowledge_platform.state" in sql
    assert "ON CONFLICT (singleton) DO NOTHING" in sql
    assert "DROP " not in sql and "GRANT " not in sql and "tenant_id" not in sql


@pytest.mark.parametrize(
    "key,value",
    [
        ("PGDATABASE", "other_database"),
        ("PGDATABASE", "postgresql://wrong.invalid/example"),
        ("PGUSER", None),
        ("PGHOST", None),
        ("KNOWLEDGE_PLATFORM_DATABASE_URL", "postgresql://app@runtime.invalid/example?dbname=other"),
    ],
)
def test_init_db_rejects_an_ambiguous_target_without_running_sql(installer, monkeypatch, key, value):
    args, logfile, sql_input = installer
    if value is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, value)
    result = subprocess.run([*args, "--init-db"], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert not logfile.exists()
    assert not sql_input.exists()
    assert "test_secret_never_in_argv" not in result.stderr


def test_init_db_leaves_database_alone_on_legacy_conflict(installer, monkeypatch):
    args, logfile, sql_input = installer
    monkeypatch.setenv("INVENTORY", json.dumps([{"name": "weknora", "package": "-", "entry_point": "weknora:install", "enabled": True}]))
    result = subprocess.run([*args, "--init-db"], check=False)
    assert result.returncode == 2 and logfile.exists()
    assert logfile.read_text().splitlines() == ["run --frozen --no-group extensions deerflow extensions list --json"]
    assert not sql_input.exists()


def test_failed_migration_does_not_enable_extension(installer, monkeypatch):
    args, logfile, sql_input = installer
    monkeypatch.setenv("SQL_STATUS", "3")
    result = subprocess.run([*args, "--init-db"], check=False)
    assert result.returncode == 3
    inventory, migrate = logfile.read_text().splitlines()
    assert inventory.endswith("extensions list --json")
    assert migrate.startswith("psql ")
    assert sql_input.exists()


@pytest.mark.parametrize("mode", ["--init-db", "--init-db-only"])
def test_explicit_initialization_can_seed_readonly_connection_from_env(installer, monkeypatch, mode):
    args, logfile, sql_input = installer
    monkeypatch.setenv("WEKNORA_TENANT_ID", "237")
    monkeypatch.setenv("WEKNORA_BASE_URL", "http://weknora.example:8080")
    monkeypatch.setenv("WEKNORA_USER_KEY", "read-secret-dont-pass")
    monkeypatch.setenv("WEKNORA_ADMIN_KEY", "admin-secret-dont-pass")

    result = subprocess.run([*args, mode], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    calls = logfile.read_text().splitlines()
    if mode == "--init-db":
        inventory, migrate, seed, install = calls
        assert inventory.endswith("extensions list --json")
        assert install.endswith("--yes --required")
    else:
        migrate, seed = calls
    assert "--single-transaction" in migrate and "--single-transaction" not in seed
    assert "--set=tenant_id=237" in seed
    assert "--set=base_url=http://weknora.example:8080" in seed
    assert "--set=management_enabled=false" in seed
    assert "read-secret-dont-pass" not in seed and "admin-secret-dont-pass" not in seed

    sql = sql_input.read_text()
    assert "CREATE TABLE IF NOT EXISTS knowledge_platform.state" in sql
    assert "UPDATE knowledge_platform.state" in sql
    assert "AND revision = 0" in sql
    assert "'WEKNORA_USER_KEY'" in sql and "'WEKNORA_ADMIN_KEY'" in sql
    assert "read-secret-dont-pass" not in sql and "admin-secret-dont-pass" not in sql
    assert "GRANT " not in sql


@pytest.mark.parametrize(
    "tenant,base_url",
    [
        ("0", "http://weknora.example"),
        ("１２", "http://weknora.example"),
        ("237", None),
        ("237", "http://user:secret@weknora.example"),
        ("237", "http://weknora.example/api/v1"),
        ("237", "http://weknora.example:90000"),
    ],
)
def test_seed_input_validation_does_not_change_the_database(installer, monkeypatch, tenant, base_url):
    args, logfile, sql_input = installer
    monkeypatch.setenv("WEKNORA_TENANT_ID", tenant)
    if base_url is not None:
        monkeypatch.setenv("WEKNORA_BASE_URL", base_url)
    result = subprocess.run([*args, "--init-db-only"], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert not logfile.exists() and not sql_input.exists()
    assert "user:secret" not in result.stderr


@pytest.mark.parametrize(
    "tenant,base_url,error",
    [
        ("472", "http://weknora.example:8080", None),
        ("", "", None),
        ("472", "", "valid HTTP(S) WEKNORA_BASE_URL"),
        ("472", "http://weknora.example\nanother line", "Invalid WeKnora registration values"),
    ],
)
def test_docker_initialization_uses_compose_to_read_deerflow_dotenv(installer, monkeypatch, tenant, base_url, error):
    args, logfile, sql_input = installer
    project = Path(args[1]).parents[2]
    dotenv = project / ".env"
    dotenv.write_text("WEKNORA_TENANT_ID=472\nWEKNORA_BASE_URL=${UPSTREAM_URL}\n")
    compose_result = {"services": {"probe": {"environment": {"WEKNORA_TENANT_ID": tenant, "WEKNORA_BASE_URL": base_url}}}}
    monkeypatch.setenv("COMPOSE_OUTPUT", json.dumps(compose_result))
    # Simulate the absence of Bash 4's mapfile builtin.
    bash_env = project / "bash-no-mapfile"
    bash_env.write_text("if type mapfile >/dev/null 2>&1; then enable -n mapfile; fi\n")
    monkeypatch.setenv("BASH_ENV", str(bash_env))
    result = subprocess.run([*args, "--init-db-only", "--postgres-container", "named-postgres"], capture_output=True, text=True, check=False)
    compose, *calls = logfile.read_text().splitlines()
    assert compose.startswith(f"docker compose --env-file {dotenv} ")
    assert compose.endswith("config --format json")
    if error:
        assert result.returncode == 2
        assert error in result.stderr
        assert not calls and not sql_input.exists()
        return
    assert result.returncode == 0, result.stderr
    migrate, *registration = calls
    assert migrate.startswith("docker exec -i named-postgres psql ")
    if tenant:
        (seed,) = registration
        assert f"--set=tenant_id={tenant}" in seed and f"--set=base_url={base_url}" in seed
    else:
        assert not registration


@pytest.mark.parametrize("initialize", ["--init-db", "--init-db-only"])
def test_explicit_runtime_role_gets_only_minimum_grants_in_schema_transaction(installer, initialize):
    args, logfile, sql_input = installer
    result = subprocess.run(
        [*args, initialize, "--runtime-role", "app", "--postgres-container", "named-postgres"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    calls = logfile.read_text().splitlines()
    if initialize == "--init-db":
        inventory, migrate, install = calls
        assert inventory.endswith("extensions list --json")
        assert install.endswith("--yes --required")
    else:
        (migrate,) = calls
    assert migrate.startswith("docker exec -i named-postgres psql ")
    assert "--single-transaction" in migrate and "--set=ON_ERROR_STOP=1" in migrate
    assert "--set=runtime_role=app" in migrate
    sql = sql_input.read_text()
    assert "CREATE TABLE IF NOT EXISTS knowledge_platform.state" in sql
    assert [line for line in sql.splitlines() if line.startswith("GRANT ")] == [
        'GRANT USAGE ON SCHEMA knowledge_platform TO :"runtime_role";',
        'GRANT SELECT, UPDATE ON TABLE knowledge_platform.state TO :"runtime_role";',
    ]


@pytest.mark.parametrize(
    "role,dsn,owner",
    [
        ("different", "postgresql://app@runtime.invalid/example", "migration_owner"),
        ("PUBLIC", "postgresql://PUBLIC@runtime.invalid/example", "migration_owner"),
        ("app", "postgresql://app@runtime.invalid/example", "app"),
        ("app", "postgresql://app@runtime.invalid/example?user=other", "migration_owner"),
        ("app", "postgresql://runtime.invalid/example", "migration_owner"),
        ('a";DROP', "postgresql://a%22%3BDROP@runtime.invalid/example", "migration_owner"),
    ],
)
def test_runtime_grant_rejects_wrong_or_ambiguous_roles_without_running_sql(installer, monkeypatch, role, dsn, owner):
    args, logfile, sql_input = installer
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_DATABASE_URL", dsn)
    monkeypatch.setenv("PGUSER", owner)
    result = subprocess.run([*args, "--init-db-only", "--runtime-role", role], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert not logfile.exists() and not sql_input.exists()


def test_runtime_grant_option_does_not_implicitly_select_initialization(installer):
    args, logfile, sql_input = installer
    result = subprocess.run([*args, "--runtime-role", "app"], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert not logfile.exists() and not sql_input.exists()


@pytest.mark.parametrize("mode", ["--init-db", "--init-db-only"])
def test_replace_connection_uses_dotenv_after_any_package_install(installer, monkeypatch, mode):
    args, logfile, sql_input = installer
    project = Path(args[1]).parents[2]
    dotenv = project / ".env"
    dotenv.write_text("WEKNORA_TENANT_ID=721\nWEKNORA_BASE_URL=${WEKNORA_HOST}\n")
    monkeypatch.setenv(
        "COMPOSE_OUTPUT",
        json.dumps(
            {
                "services": {
                    "probe": {
                        "environment": {
                            "WEKNORA_TENANT_ID": "721",
                            "WEKNORA_BASE_URL": "http://new-weknora:8080",
                        }
                    }
                }
            }
        ),
    )
    monkeypatch.setenv("WEKNORA_ADMIN_KEY", "do-not-persist-this-key")
    result = subprocess.run(
        [*args, mode, "--replace-connection", "--postgres-container", "named-postgres", "--runtime-role", "app"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    compose, *steps, replace = logfile.read_text().splitlines()
    assert compose.startswith(f"docker compose --env-file {dotenv} ")
    if mode == "--init-db":
        listing, package_install = steps
        assert listing.endswith("extensions list --json")
        assert package_install.endswith("--yes --required")
    else:
        assert not steps
    assert replace.startswith("docker exec -i named-postgres psql ")
    assert "--single-transaction" in replace and "--set=runtime_role=app" in replace
    assert "--set=tenant_id=721" in replace and "--set=base_url=http://new-weknora:8080" in replace
    assert "do-not-persist-this-key" not in replace + sql_input.read_text()


def test_failed_package_install_leaves_connection_untouched(installer, monkeypatch):
    args, logfile, sql_input = installer
    monkeypatch.setenv("WEKNORA_TENANT_ID", "721")
    monkeypatch.setenv("WEKNORA_BASE_URL", "http://new-weknora")
    monkeypatch.setenv("INSTALL_STATUS", "23")
    result = subprocess.run([*args, "--init-db", "--replace-connection"], capture_output=True, text=True, check=False)
    assert result.returncode == 23
    assert len(logfile.read_text().splitlines()) == 2
    assert not sql_input.exists()


def test_replace_requires_explicit_tenant_before_work(installer):
    args, logfile, sql_input = installer
    result = subprocess.run([*args, "--init-db", "--replace-connection"], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert "WEKNORA_TENANT_ID" in result.stderr
    assert not logfile.exists() and not sql_input.exists()


@pytest.mark.parametrize(
    "base_url",
    [
        "http://10.999.0.1",
        "http://weknora%2fother",
        "http://[::1]suffix",
        "http://[::1]:",
    ],
)
def test_replace_rejects_urls_the_runtime_cannot_use(installer, monkeypatch, base_url):
    args, logfile, sql_input = installer
    monkeypatch.setenv("WEKNORA_TENANT_ID", "721")
    monkeypatch.setenv("WEKNORA_BASE_URL", base_url)
    result = subprocess.run([*args, "--init-db", "--replace-connection"], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert not logfile.exists() and not sql_input.exists()
