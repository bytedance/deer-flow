"""Production Compose dotenv selection is explicit and shared by all consumers."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
import test_deploy_dotenv_secrets as deploy_secret_tests
from test_deploy_dotenv_secrets import BASH, _run_deploy_build, _worktree
from test_deploy_home_writability import _run_deploy
from test_deploy_home_writability import deploy_fixture as deploy_fixture

pytestmark = pytest.mark.skipif(BASH is None, reason="repo shell-script tests need Git Bash on Windows")


@pytest.mark.parametrize("selector_kind", ["relative", "absolute", "spaces"])
def test_deploy_selects_one_env_file_for_build_and_secret_probe(tmp_path, selector_kind):
    worktree = _worktree(tmp_path)
    (worktree / ".env").write_text("UV_EXTRAS=redis\n", encoding="utf-8")
    selected = worktree / ("profiles/stage.env" if selector_kind != "spaces" else "profiles with spaces/stage env")
    selected.parent.mkdir()
    selected.write_text("UV_EXTRAS=discord\n", encoding="utf-8")
    selector = str(selected) if selector_kind == "absolute" else str(selected.relative_to(worktree))

    _, _, args, config_args, _, _ = _run_deploy_build(
        tmp_path,
        worktree,
        shell_env={"DEER_FLOW_COMPOSE_ENV_FILE": selector},
        compose_environment={"BETTER_AUTH_SECRET": "test-auth", "DEER_FLOW_INTERNAL_AUTH_TOKEN": "test-internal"},
    )

    assert "--env-file" in args
    env_arg = args[args.index("--env-file") + 1]
    assert config_args[config_args.index("--env-file") + 1] == env_arg
    probe = subprocess.run(
        [BASH, "-c", 'test -f "$1" && cmp -s "$1" "$2"', "--", env_arg, str(selected)],
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert probe.returncode == 0, "Compose and its secret probe must read the selected file"


@pytest.mark.parametrize("invalid_kind", ["missing", "directory", "unreadable"])
def test_deploy_rejects_invalid_explicit_env_file_before_docker(tmp_path, invalid_kind):
    worktree = _worktree(tmp_path)
    selected = worktree / "stage.env"
    if invalid_kind == "directory":
        selected.mkdir()
    elif invalid_kind == "unreadable":
        if os.name != "posix":
            pytest.skip("file read permissions require a POSIX filesystem")
        if os.geteuid() == 0:
            pytest.skip("root can read files despite removed read permissions")
        selected.write_text("UV_EXTRAS=discord\n", encoding="utf-8")

    original_mode = selected.stat().st_mode if invalid_kind == "unreadable" else None
    try:
        if original_mode is not None:
            selected.chmod(0o000)
            if os.access(selected, os.R_OK):
                pytest.skip("filesystem does not enforce file read permissions")

        result, _, args, config_args, _, _ = _run_deploy_build(
            tmp_path,
            worktree,
            shell_env={"DEER_FLOW_COMPOSE_ENV_FILE": str(selected)},
            compose_environment={"BETTER_AUTH_SECRET": "test-auth", "DEER_FLOW_INTERNAL_AUTH_TOKEN": "test-internal"},
            check=False,
        )
    finally:
        if original_mode is not None:
            selected.chmod(original_mode)

    assert result.returncode != 0
    assert "DEER_FLOW_COMPOSE_ENV_FILE" in result.stderr
    assert not args
    assert not config_args


def test_deploy_reads_uv_extras_from_selected_env_file(tmp_path):
    worktree = _worktree(tmp_path)
    (worktree / ".env").write_text("UV_EXTRAS=redis\n", encoding="utf-8")
    selected = worktree / "stage.env"
    selected.write_text("UV_EXTRAS=discord\n", encoding="utf-8")
    capture = tmp_path / "selected-extras.txt"
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(
        '#!/usr/bin/env sh\nprintf "%s" "${UV_EXTRAS:-}" > "$CAPTURE_EXTRAS"\nexit 0\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    env = os.environ.copy()
    env.pop("UV_EXTRAS", None)
    env.update(
        PATH=f"{docker.parent}{os.pathsep}{env['PATH']}",
        DEER_FLOW_COMPOSE_ENV_FILE=str(selected),
        DEER_FLOW_HOME=str(tmp_path / "home"),
        BETTER_AUTH_SECRET="test-auth",
        DEER_FLOW_INTERNAL_AUTH_TOKEN="test-internal",
        CAPTURE_EXTRAS=str(capture),
    )

    result = subprocess.run(
        [BASH, str(worktree / "scripts/deploy.sh"), "build"],
        cwd=worktree,
        env=env,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8") == "discord"


@pytest.mark.parametrize("use_selector", [False, True, ""], ids=["default", "selected", "empty"])
def test_compose_uses_selected_env_for_gateway_and_provisioner(tmp_path, use_selector):
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("real Docker Compose CLI required to render the production project")
    version = subprocess.run([docker, "compose", "version"], capture_output=True, check=False, timeout=15)
    if version.returncode:
        pytest.skip("Docker Compose plugin unavailable")

    worktree = _worktree(tmp_path)
    (worktree / ".env").write_text("DEERFLOW_ENV_SELECTION_TEST=default\n", encoding="utf-8")
    selected = worktree / "stage.env"
    selected.write_text("DEERFLOW_ENV_SELECTION_TEST=stage\n", encoding="utf-8")
    env = os.environ.copy()
    env.pop("DEER_FLOW_COMPOSE_ENV_FILE", None)
    if use_selector == "":
        env["DEER_FLOW_COMPOSE_ENV_FILE"] = ""
    elif use_selector:
        env["DEER_FLOW_COMPOSE_ENV_FILE"] = str(selected)
    env.update(
        DEER_FLOW_HOME=str(tmp_path / "home"),
        DEER_FLOW_CONFIG_PATH=str(worktree / "config.yaml"),
        DEER_FLOW_EXTENSIONS_CONFIG_PATH=str(worktree / "extensions_config.json"),
        BETTER_AUTH_SECRET="test-auth",
        DEER_FLOW_INTERNAL_AUTH_TOKEN="test-internal",
    )
    result = subprocess.run(
        [docker, "compose", "--env-file", str(selected if use_selector else worktree / ".env"), "-f", str(worktree / "docker/docker-compose.yaml"), "config", "--format", "json"],
        cwd=worktree,
        env=env,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    for service in ("gateway", "provisioner"):
        assert config["services"][service]["environment"]["DEERFLOW_ENV_SELECTION_TEST"] == ("stage" if use_selector else "default")


def test_deploy_down_still_works_when_selected_env_file_was_removed(deploy_fixture):
    worktree, env, home, capture = deploy_fixture
    env["DEER_FLOW_COMPOSE_ENV_FILE"] = str(worktree / "profiles/missing.env")
    env.pop("BETTER_AUTH_SECRET")
    env.pop("DEER_FLOW_INTERNAL_AUTH_TOKEN")

    result = _run_deploy(deploy_fixture, "down")

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines()[-1] == "down"
    assert not list(home.iterdir())


def test_deploy_env_file_reaches_containers_through_real_compose(tmp_path, monkeypatch):
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("real Docker Compose CLI required for the native launcher probe")
    version = subprocess.run([docker, "compose", "version"], capture_output=True, check=False, timeout=15)
    if version.returncode:
        pytest.skip("Docker Compose plugin unavailable")

    worktree = _worktree(tmp_path)
    (worktree / ".env").write_text("NOT_A_SECRET=default\n", encoding="utf-8")
    selected = worktree / "profiles with spaces" / "stage env"
    selected.parent.mkdir()
    selected.write_text("BETTER_AUTH_SECRET=test-auth\nDEER_FLOW_INTERNAL_AUTH_TOKEN=test-internal\nDEERFLOW_ENV_SELECTION_TEST=stage\n", encoding="utf-8")

    rendered = tmp_path / "rendered-project.json"
    stub = deploy_secret_tests._FAKE_DOCKER.replace("#!/usr/bin/env sh", "#!/usr/bin/env bash", 1)
    prefix, suffix = stub.rsplit("exit 0\n", 1)
    stub = (
        prefix
        + """args=()
for arg in "$@"; do
    [ "$arg" != "build" ] || break
    args+=("$arg")
done
"$REAL_DOCKER" "${args[@]}" config --format json > "$CAPTURE_RENDERED_PROJECT"
exit 0
"""
        + suffix
    )
    monkeypatch.setattr(deploy_secret_tests, "_FAKE_DOCKER", stub)

    _, observed, _, _, _, home = _run_deploy_build(
        tmp_path,
        worktree,
        shell_env={"DEER_FLOW_COMPOSE_ENV_FILE": str(selected), "CAPTURE_RENDERED_PROJECT": str(rendered)},
        real_docker=docker,
    )
    project = json.loads(rendered.read_text(encoding="utf-8"))
    for service in ("gateway", "provisioner"):
        assert project["services"][service]["environment"]["DEERFLOW_ENV_SELECTION_TEST"] == "stage"

    assert observed["BETTER_AUTH_SECRET"] == ""
    assert observed["DEER_FLOW_INTERNAL_AUTH_TOKEN"] == ""
    assert project["services"]["frontend"]["environment"]["BETTER_AUTH_SECRET"] == "test-auth"
    assert project["services"]["gateway"]["environment"]["DEER_FLOW_INTERNAL_AUTH_TOKEN"] == "test-internal"
    for key in ("BETTER_AUTH_SECRET", "DEER_FLOW_INTERNAL_AUTH_TOKEN"):
        assert not (home / deploy_secret_tests.PERSISTED_FILE[key]).exists(), f"Selected dotenv {key} must not be replaced with a generated secret"


# ── Runtime paths from the selected env file ────────────────────────────────

PATH_KEYS = ("DEER_FLOW_HOME", "DEER_FLOW_CONFIG_PATH", "DEER_FLOW_EXTENSIONS_CONFIG_PATH")
# Values the fixtures set in .env; an exported copy in the test runner would win over them.
DOTENV_OVERRIDE_KEYS = ("PORT", "BIND_HOST", "DEER_FLOW_DOCKER_SOCKET")

# Only `docker compose ... config` reaches the real client: the script's own
# probes, and the project its `up`, `down` or `logs` call would manage. Every other
# call is recorded and succeeds, so no container is touched.
_RENDERING_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$CAPTURE_DOCKER_CALLS"
case " $* " in
  *" config "*|*" version "*) exec "$REAL_DOCKER" "$@" ;;
  *" up "*|*" down "*|*" logs "*)
    args=()
    for arg in "$@"; do
      case "$arg" in up|down|logs) break ;; esac
      args+=("$arg")
    done
    printf '%s\\n' "$@" > "$CAPTURE_ACTION_ARGS"
    exec "$REAL_DOCKER" "${args[@]}" config --format json > "$CAPTURE_RENDERED_PROJECT"
    ;;
esac
exit 0
"""


def _real_docker() -> str:
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("real Docker Compose CLI required to render the production project")
    if subprocess.run([docker, "compose", "version"], capture_output=True, check=False, timeout=15).returncode:
        pytest.skip("Docker Compose plugin unavailable")
    return docker


def _operator_locations(root: Path) -> dict[str, Path]:
    """Config and state outside the checkout defaults, in provisioner mode so sandbox detection shows which config was read."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text("sandbox:\n  use: deerflow.community.aio_sandbox:AioSandboxProvider\n  provisioner_url: http://provisioner:8002\n", encoding="utf-8")
    (root / "extensions_config.json").write_text('{"mcpServers":{},"skills":{}}\n', encoding="utf-8")
    return {"DEER_FLOW_HOME": root / "home", "DEER_FLOW_CONFIG_PATH": root / "config.yaml", "DEER_FLOW_EXTENSIONS_CONFIG_PATH": root / "extensions_config.json"}


def _run_rendering_deploy(tmp_path: Path, worktree: Path, *, command: str = "start", shell_env: dict[str, str] | None = None, cwd: Path | None = None, docker_stub: str = _RENDERING_DOCKER):
    """Run a production entry point against the rendering stub; return the process and its capture files."""
    docker = _real_docker()
    bin_dir = tmp_path / "rendering-bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "docker").write_text(docker_stub, encoding="utf-8")
    (bin_dir / "docker").chmod(0o755)
    rendered = tmp_path / "rendered-project.json"
    action_args = tmp_path / "action-args.txt"
    calls = tmp_path / "docker-calls.txt"

    env = os.environ.copy()
    for key in (*PATH_KEYS, *deploy_secret_tests.SECRETS, "DEER_FLOW_COMPOSE_ENV_FILE", "DEER_FLOW_COMPOSE_POSTGRES", "DEER_FLOW_POSTGRES_PASSWORD", "DEER_FLOW_POSTGRES_BOOTSTRAP_PASSWORD_FILE", "UV_EXTRAS", *DOTENV_OVERRIDE_KEYS):
        env.pop(key, None)
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        REAL_DOCKER=docker,
        CAPTURE_RENDERED_PROJECT=str(rendered),
        CAPTURE_ACTION_ARGS=str(action_args),
        CAPTURE_DOCKER_CALLS=str(calls),
    )
    env.update(shell_env or {})
    entry = [str(worktree / "scripts" / "docker.sh"), "logs", "--prod"] if command == "logs" else [str(worktree / "scripts" / "deploy.sh"), command]
    result = subprocess.run([BASH, *entry], cwd=cwd or worktree, env=env, encoding="utf-8", capture_output=True, check=False, timeout=180)
    return result, rendered, action_args, calls


def _render_deploy(tmp_path: Path, worktree: Path, *, command: str = "start", shell_env: dict[str, str] | None = None, cwd: Path | None = None):
    """Run a production entry point and return its rendered project, arguments and Docker calls."""
    result, rendered, action_args, calls = _run_rendering_deploy(tmp_path, worktree, command=command, shell_env=shell_env, cwd=cwd)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(rendered.read_text(encoding="utf-8")), action_args.read_text(encoding="utf-8").splitlines(), calls.read_text(encoding="utf-8").splitlines()


def _resolved(rendered: str) -> str:
    """The value Compose uses: ``config`` output writes each literal ``$`` as ``$$``."""
    return rendered.replace("$$", "$")


def _mounted_locations(project: dict) -> dict[str, str]:
    """Host paths the production project uses for the three runtime locations."""
    gateway = project["services"]["gateway"]
    sources = {volume["target"]: _resolved(volume["source"]) for volume in gateway["volumes"]}
    return {
        "DEER_FLOW_HOME": sources["/app/backend/.deer-flow"],
        "DEER_FLOW_CONFIG_PATH": sources["/app/backend/config.yaml"],
        "DEER_FLOW_EXTENSIONS_CONFIG_PATH": sources["/app/backend/extensions_config.json"],
    }


def _same_path(left: str | Path, right: str | Path) -> bool:
    return Path(left).resolve() == Path(right).resolve()


def _native_docker_arg(value: str) -> str:
    """Translate paths captured by the Bash stub before native Docker sees them."""
    if os.name != "nt" or not value.startswith("/"):
        return value
    result = subprocess.run(
        [BASH, "-c", 'cygpath -m "$1"', "bash", value],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=10,
    )
    return result.stdout.rstrip("\n")


def _assert_stack_uses(project: dict, up_args: list[str], locations: dict[str, Path], worktree: Path) -> None:
    for key, mounted in _mounted_locations(project).items():
        assert _same_path(mounted, locations[key]), (key, mounted)
    home = locations["DEER_FLOW_HOME"]
    assert _same_path(_resolved(project["services"]["gateway"]["environment"]["DEER_FLOW_HOST_BASE_DIR"]), home)
    assert _same_path(_resolved(project["services"]["provisioner"]["environment"]["THREADS_HOST_PATH"]), home / "threads")
    # Sandbox detection read the operator's config, which selects provisioner mode.
    assert "provisioner" in up_args[up_args.index("up") + 1 :]
    # Secrets were persisted in the home the stack mounts, not in the checkout.
    for key in deploy_secret_tests.SECRETS:
        assert (home / deploy_secret_tests.PERSISTED_FILE[key]).is_file(), key
    assert not (worktree / "backend" / ".deer-flow").exists()


def _dotenv_lines(locations: dict[str, Path], spelling: str) -> str:
    # Forward slashes: a double-quoted dotenv value would read a Windows backslash as an escape.
    home, config, extensions = (locations[key].as_posix() for key in PATH_KEYS)
    if spelling == "plain":
        return f"DEER_FLOW_HOME={home}\nDEER_FLOW_CONFIG_PATH={config}\nDEER_FLOW_EXTENSIONS_CONFIG_PATH={extensions}\n"
    if spelling == "single-quoted":
        # Literal: Compose does not interpolate `$` inside single quotes.
        return f"DEER_FLOW_HOME='{home}'\nDEER_FLOW_CONFIG_PATH='{config}'\nDEER_FLOW_EXTENSIONS_CONFIG_PATH='{extensions}'\n"
    if spelling == "escaped":
        # Double quotes decode `\t`, which Compose's JSON output escapes again.
        home, config, extensions = (path.replace("\t", "\\t") for path in (home, config, extensions))
        return f'DEER_FLOW_HOME="{home}"\nDEER_FLOW_CONFIG_PATH="{config}"\nDEER_FLOW_EXTENSIONS_CONFIG_PATH="{extensions}"\n'
    # Forms a KEY=VALUE grep misreads: an export prefix with spaces and an
    # inline comment, a colon, and interpolation of an earlier line.
    return f"export DEER_FLOW_HOME = '{home}' # runtime home\nDEER_FLOW_CONFIG_PATH: \"{config}\"\nEXTENSIONS_DIR={extensions.rsplit('/', 1)[0]}\nDEER_FLOW_EXTENSIONS_CONFIG_PATH=${{EXTENSIONS_DIR}}/extensions_config.json\n"


def _render_directly(env_file: Path, worktree: Path) -> dict:
    """The project a direct ``docker compose --env-file`` run of the same file renders."""
    env = {key: value for key, value in os.environ.items() if key not in PATH_KEYS}
    env.update(BETTER_AUTH_SECRET="direct", DEER_FLOW_INTERNAL_AUTH_TOKEN="direct")
    command = [_real_docker(), "compose", "--env-file", str(env_file), "-f", str(worktree / "docker" / "docker-compose.yaml"), "config", "--format", "json"]
    return json.loads(subprocess.run(command, cwd=worktree, env=env, encoding="utf-8", capture_output=True, check=True, timeout=60).stdout)


@pytest.mark.parametrize(
    ("selection", "spelling", "location_dir"),
    [
        ("default", "plain", "operator"),
        ("selected", "plain", "operator"),
        ("default", "compose-forms", "operator"),
        ("default", "plain", f"operator 部署 dir & {'(long)' if os.name == 'nt' else '<long>'} name that runs well past eighty columns of rendered yaml"),
        ("default", "single-quoted", "operator $HOME $$ dir"),
        pytest.param("default", "escaped", "operator\ttab dir", marks=pytest.mark.skipif(os.name == "nt", reason="Windows file names cannot hold a tab")),
    ],
    ids=["root-env", "selected-profile", "compose-forms", "special-characters", "literal-dollars", "json-escaped-characters"],
)
def test_deploy_takes_runtime_paths_from_the_env_file(tmp_path, selection, spelling, location_dir):
    """Compose mounts what the env file names, so the script must create, seed and fill the same locations."""
    worktree = _worktree(tmp_path)
    locations = _operator_locations(tmp_path / location_dir)
    shell_env = {}
    env_file = worktree / ".env"
    if selection == "selected":
        # The root .env names other locations; the selected profile wins.
        env_file.write_text(_dotenv_lines(_operator_locations(tmp_path / "decoy"), "plain"), encoding="utf-8")
        env_file = worktree / "profiles" / "stage.env"
        env_file.parent.mkdir()
        shell_env["DEER_FLOW_COMPOSE_ENV_FILE"] = "profiles/stage.env"
    env_file.write_text(_dotenv_lines(locations, spelling), encoding="utf-8")

    project, up_args, _ = _render_deploy(tmp_path, worktree, shell_env=shell_env)

    _assert_stack_uses(project, up_args, locations, worktree)
    assert _mounted_locations(_render_directly(env_file, worktree)) == _mounted_locations(project)


def test_deploy_roots_a_relative_env_file_path_at_the_checkout(tmp_path):
    """Compose would root a relative bind source at docker/, apart from where the script seeds and persists."""
    worktree = _worktree(tmp_path)
    locations = _operator_locations(worktree / "operator")
    (worktree / ".env").write_text(
        "DEER_FLOW_HOME=operator/home\nDEER_FLOW_CONFIG_PATH=./operator/config.yaml\nDEER_FLOW_EXTENSIONS_CONFIG_PATH=operator/extensions_config.json\n",
        encoding="utf-8",
    )

    # Started from outside the checkout, as `make -C` or an absolute script path would.
    project, up_args, _ = _render_deploy(tmp_path, worktree, cwd=tmp_path)

    _assert_stack_uses(project, up_args, locations, worktree)
    for mounted in _mounted_locations(project).values():
        assert Path(mounted).is_absolute(), mounted


def test_deploy_keeps_a_shell_path_ahead_of_the_env_file(tmp_path):
    worktree = _worktree(tmp_path)
    (worktree / ".env").write_text(_dotenv_lines(_operator_locations(tmp_path / "dotenv"), "plain"), encoding="utf-8")
    locations = _operator_locations(tmp_path / "shell")

    project, up_args, _ = _render_deploy(tmp_path, worktree, shell_env={key: str(path) for key, path in locations.items()})

    _assert_stack_uses(project, up_args, locations, worktree)


@pytest.mark.parametrize("dotenv", ["", "OTHER=1\n", "DEER_FLOW_HOME=\n", "DEER_FLOW_HOME=${UNSET_DEPLOY_HOME}\n"], ids=["no-file", "not-named", "empty", "unset-interpolation"])
def test_deploy_falls_back_to_the_checkout_defaults(tmp_path, dotenv):
    worktree = _worktree(tmp_path)
    if dotenv:
        (worktree / ".env").write_text(dotenv, encoding="utf-8")

    project, _, calls = _render_deploy(tmp_path, worktree)

    defaults = {"DEER_FLOW_HOME": worktree / "backend" / ".deer-flow", "DEER_FLOW_CONFIG_PATH": worktree / "config.yaml", "DEER_FLOW_EXTENSIONS_CONFIG_PATH": worktree / "extensions_config.json"}
    for key, mounted in _mounted_locations(project).items():
        assert _same_path(mounted, defaults[key]), (key, mounted)
    # The secret probes still run; a path probe runs only for a file that names the key.
    probes = [call for call in calls if " config" in call and " up" not in call]
    assert len(probes) == len(deploy_secret_tests.SECRETS) + (1 if "DEER_FLOW_HOME" in dotenv else 0), calls


def test_deploy_summary_reads_port_and_bind_host_like_compose(tmp_path):
    """The summary reports what Compose resolved, not the raw dotenv text."""
    worktree = _worktree(tmp_path)
    (worktree / ".env").write_text('PORT="3026" # public port\nBIND_HOST=${DEPLOY_TEST_BIND_HOST}\n', encoding="utf-8")

    result, rendered, _, _ = _run_rendering_deploy(tmp_path, worktree, shell_env={"DEPLOY_TEST_BIND_HOST": "0.0.0.0"})

    assert result.returncode == 0, result.stdout + result.stderr
    published = json.loads(rendered.read_text(encoding="utf-8"))["services"]["nginx"]["ports"]
    assert [(port["host_ip"], port["published"]) for port in published] == [("0.0.0.0", "3026")]
    assert "Application: http://localhost:3026\n" in result.stdout
    assert "Bound to 0.0.0.0 — reachable from the network." in result.stdout


def test_deploy_resolves_summary_values_before_starting(tmp_path):
    """A dotenv probe that fails once the stack is up must not turn a healthy start into a failure."""
    worktree = _worktree(tmp_path)
    (worktree / ".env").write_text("PORT=3026\nBIND_HOST=0.0.0.0\n", encoding="utf-8")
    stub = _RENDERING_DOCKER.replace(
        'case " $* " in',
        'case " $* " in\n  *" up "*) touch "$CAPTURE_UP_DONE" ;;\n  *" config "*) [ -e "$CAPTURE_UP_DONE" ] && exit 1 ;;\nesac\ncase " $* " in',
        1,
    )

    result, _, _, _ = _run_rendering_deploy(tmp_path, worktree, shell_env={"CAPTURE_UP_DONE": str(tmp_path / "up-done")}, docker_stub=stub)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Application: http://localhost:3026\n" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="Docker socket preflight checks a Unix socket file")
def test_deploy_aio_socket_preflight_reads_the_env_file_like_compose(tmp_path, monkeypatch):
    """A rootless or Colima socket written with ${VAR} and a comment passes the preflight Compose would mount."""
    worktree = _worktree(tmp_path)
    (worktree / "config.yaml").write_text("sandbox:\n  use: deerflow.community.aio_sandbox:AioSandboxProvider\n", encoding="utf-8")
    socket_dir = tmp_path / "run"
    socket_dir.mkdir()
    listener = socket.socket(socket.AF_UNIX)
    # A relative name keeps long temp roots (macOS /var/folders) under the AF_UNIX path limit.
    monkeypatch.chdir(socket_dir)
    listener.bind("docker.sock")
    (worktree / ".env").write_text("DEER_FLOW_DOCKER_SOCKET=${DEPLOY_TEST_SOCKET_DIR}/docker.sock # rootless Docker\n", encoding="utf-8")

    try:
        project, _, _ = _render_deploy(tmp_path, worktree, shell_env={"DEPLOY_TEST_SOCKET_DIR": str(socket_dir)})
    finally:
        listener.close()

    mounts = project["services"]["gateway"]["volumes"]
    assert any(mount["source"] == str(socket_dir / "docker.sock") and mount["target"] == "/var/run/docker.sock" for mount in mounts), mounts


def test_deploy_down_uses_selected_paths_without_preparing_missing_mounts(tmp_path):
    worktree = _worktree(tmp_path)
    profile = worktree / "profiles" / "stage.env"
    profile.parent.mkdir()
    relative_paths = {
        "DEER_FLOW_HOME": Path("runtime-state/home"),
        "DEER_FLOW_CONFIG_PATH": Path("unmounted/config.yaml"),
        "DEER_FLOW_EXTENSIONS_CONFIG_PATH": Path("unmounted/extensions_config.json"),
    }
    profile.write_text(_dotenv_lines(relative_paths, "plain"), encoding="utf-8")

    project, args, _ = _render_deploy(
        tmp_path,
        worktree,
        command="down",
        shell_env={"DEER_FLOW_COMPOSE_ENV_FILE": "profiles/stage.env"},
        cwd=tmp_path,
    )

    assert args[-1] == "down"
    selected = args[args.index("--env-file") + 1]
    assert _same_path(_native_docker_arg(selected), profile)
    for key, mounted in _mounted_locations(project).items():
        assert _same_path(mounted, worktree / relative_paths[key])
    assert not (worktree / "runtime-state").exists()
    assert not (worktree / "unmounted").exists()


@pytest.mark.parametrize("shell_opt_in", [None, ""], ids=["opt-in-from-profile", "disabled-in-shell"])
def test_deploy_postgres_overlay_respects_selected_env_file(tmp_path, shell_opt_in):
    worktree = _worktree(tmp_path)
    (worktree / ".env").write_text("DEER_FLOW_COMPOSE_POSTGRES=0\n", encoding="utf-8")
    password = "local-test-password"
    bootstrap = tmp_path / "postgres bootstrap.local"
    bootstrap.write_text("db-only-test-secret\n", encoding="utf-8")
    dsn = f"postgresql://deerflow:{password}@postgres:5432/deerflow"
    (worktree / "pg.env").write_text(
        f"DEER_FLOW_COMPOSE_POSTGRES: '1'\nDEER_FLOW_POSTGRES_PASSWORD={password}\nDEER_FLOW_POSTGRES_BOOTSTRAP_PASSWORD_FILE={bootstrap.as_posix()}\nDATABASE_URL={dsn}\nUV_EXTRAS=discord\n",
        encoding="utf-8",
    )
    shell = {"DEER_FLOW_COMPOSE_ENV_FILE": "pg.env"}
    if shell_opt_in is not None:
        shell["DEER_FLOW_COMPOSE_POSTGRES"] = shell_opt_in
    project, _, _ = _render_deploy(tmp_path, worktree, shell_env=shell, command="")

    services = project["services"]
    gateway = services["gateway"]
    assert gateway["environment"]["DATABASE_URL"] == dsn
    assert gateway["depends_on"]["redis"]["condition"] == "service_healthy"
    if shell_opt_in is None:
        postgres = services["postgres"]
        assert gateway["depends_on"]["postgres"]["condition"] == "service_healthy"
        assert set(gateway["build"]["args"]["UV_EXTRAS"].split()) == {"discord", "postgres"}
        assert postgres["environment"]["POSTGRES_USER"] == "postgres"
        assert postgres["environment"]["DEER_FLOW_POSTGRES_PASSWORD"] == password
        assert postgres["environment"]["POSTGRES_PASSWORD_FILE"] == "/run/secrets/postgres_bootstrap_password"
        assert _same_path(project["secrets"]["postgres_bootstrap_password"]["file"], bootstrap)
        granted = {name for name, service in services.items() if any(s["source"] == "postgres_bootstrap_password" for s in service.get("secrets", []))}
        assert granted == {"postgres"}
        assert "db-only-test-secret" not in json.dumps(services)
        assert not postgres.get("ports")
        assert "deer-flow" in postgres["networks"]
        assert any(mount["source"] == "postgres-data" and mount["target"] == "/var/lib/postgresql/data" for mount in postgres["volumes"])
    else:
        assert "postgres" not in services
        assert "postgres" not in gateway["depends_on"]
        assert gateway["build"]["args"]["UV_EXTRAS"] == "discord"

    logged, args, _ = _render_deploy(tmp_path, worktree, shell_env=shell, command="logs")
    assert args[-2:] == ["logs", "-f"]
    assert set(logged["services"]) == set(services)


def test_deploy_can_stop_postgres_after_env_file_is_removed(tmp_path):
    worktree = _worktree(tmp_path)
    profile = worktree / "pg.env"
    profile.write_text("DEER_FLOW_COMPOSE_POSTGRES=1\nDEER_FLOW_POSTGRES_PASSWORD=test-only\n", encoding="utf-8")
    shell = {"DEER_FLOW_COMPOSE_ENV_FILE": str(profile)}
    started, _, _ = _render_deploy(tmp_path, worktree, command="start", shell_env=shell)
    assert "postgres" in started["services"]

    profile.unlink()
    project, args, _ = _render_deploy(tmp_path, worktree, shell_env=shell, command="down")

    assert "postgres" in project["services"]
    assert args[-1] == "down"  # A normal stop preserves the named database volume.


def test_bundled_postgres_initializes_a_database_scoped_login(tmp_path):
    docker = _real_docker()
    worktree = _worktree(tmp_path)
    directory = worktree / "docker"
    bootstrap = tmp_path / "postgres-bootstrap-password"
    bootstrap.write_text("separate-bootstrap-secret\n", encoding="utf-8")
    # Only the database is started. A unique project owns its network and volume.
    base = directory / "test-base.yaml"
    base.write_text("services:\n  gateway:\n    image: scratch\nnetworks:\n  deer-flow: {}\n", encoding="utf-8")
    password = "app's $pecial password"
    env = {**os.environ, "DEER_FLOW_POSTGRES_PASSWORD": password, "DEER_FLOW_POSTGRES_BOOTSTRAP_PASSWORD_FILE": bootstrap.as_posix(), "PGPASSWORD": password}
    command = [docker, "compose", "-p", f"deerflow-test-{uuid4().hex}", "-f", str(base), "-f", str(directory / "docker-compose.postgres.yaml")]

    def compose(*args):
        return subprocess.run([*command, *args], env=env, cwd=directory, capture_output=True, encoding="utf-8", check=True, timeout=90).stdout.strip()

    image = compose("config", "--images", "postgres")
    if subprocess.run([docker, "image", "inspect", image], capture_output=True, timeout=15).returncode:
        pytest.skip(f"offline Docker test requires a running daemon with {image} already available")
    try:
        compose("up", "--pull", "never", "--no-build", "-d", "--wait", "--wait-timeout", "60", "postgres")
        query = "SELECT current_user = pg_get_userbyid(datdba), rolsuper, rolcreatedb, rolcreaterole FROM pg_database, pg_roles WHERE datname = current_database() AND rolname = current_user"
        assert compose("exec", "-T", "-e", "PGPASSWORD", "postgres", "psql", "-XAt", "-h", "127.0.0.1", "-U", "deerflow", "-d", "deerflow", "-c", query) == "t|f|f|f"
    finally:
        compose("down", "--volumes")
