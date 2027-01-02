"""Exercise startup config admission before real optional dependency detection."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from support.shell import require_script_bash

REPO_ROOT = Path(__file__).resolve().parents[2]

# Keep the complete launcher and detector, replacing process/service operations.
# Stop at dependency synchronization, before any service can be launched.
_PRELUDE = """
git() { return 1; }
lsof() { return 1; }
pgrep() { return 1; }
nginx() { return 0; }
sleep() { return 0; }
if [ -d 'tool chain' ]; then
    export PATH="tool chain:$PATH"
else
    python3() { "$TEST_PYTHON" "$@"; }
    env() {
        if [ "$1" = python3 ]; then shift; python3 "$@"; else command env "$@"; fi
    }
fi
uv() {
    if [ "$1" = run ]; then return 0; fi
    printf '%s\\n' "$@" > "$TEST_UV_ARGS"; return 73
}
source "$1" "$2"
"""

_ORDERING_PRELUDE = """
git() { return 1; }
lsof() { return 1; }
pgrep() { return 1; }
nginx() { return 0; }
ss() { return 1; }
netstat() { return 1; }
powershell.exe() { return 1; }
sleep() { return 0; }
python3() { "$TEST_PYTHON" "$@"; }
env() {
    if [ "$1" = python3 ]; then shift; python3 "$@"; else command env "$@"; fi
}
sh() { return 0; }
uv() {
    if [ "$1" = run ]; then
        printf 'probe\\n' >> "$TEST_EVENT_LOG"
        if [ -f "$TEST_PROBE_FAIL" ]; then
            return 1
        fi
        return 0
    fi
    if [ "$1" = sync ]; then
        printf 'sync\\n' >> "$TEST_EVENT_LOG"
        touch "$TEST_SYNC_SENTINEL"
        return 0
    fi
    return 1
}
export -f lsof ss netstat powershell.exe
source "$@"
"""

_REAL_UPGRADE_PRELUDE = """
# Let Bash resolve drive letters before adding the shim to its colon-separated PATH.
uv_bin=$(cd "$TEST_UV_BIN" && pwd) || exit 1
export PATH="$uv_bin:$PATH"
git() { return 1; }
lsof() { return 1; }
pgrep() { return 1; }
nginx() { return 0; }
ss() { return 1; }
netstat() { return 1; }
powershell.exe() { return 1; }
sleep() { return 0; }
python3() { "$TEST_PYTHON" "$@"; }
env() {
    if [ "$1" = python3 ]; then shift; python3 "$@"; else command env "$@"; fi
}
sh() { return 0; }
export -f lsof ss netstat powershell.exe
source "$@"
"""


@pytest.mark.parametrize("mode", ["--dev", "--prod"])
@pytest.mark.parametrize(
    "config_source",
    ["project-env", "project-dotenv", "explicit", "relative", "relative-shadowed", "relative-missing", "relative-toolchain", "checkout", "legacy", "missing", "project-directory"],
)
def test_serve_config_presence_reaches_dependency_sync(tmp_path: Path, mode: str, config_source: str) -> None:
    bash = require_script_bash()
    checkout = tmp_path / "checkout"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    (checkout / "backend").mkdir()
    for name in ("serve.sh", "dotenv_exports.py", "detect_uv_extras.py"):
        shutil.copy2(REPO_ROOT / "scripts" / name, scripts / name)
    (scripts / "nginx-local-conf.sh").write_text("printf 'test-nginx.conf\\n'\n", encoding="utf-8")
    (scripts / "cleanup-containers.sh").write_text("exit 0\n", encoding="utf-8")
    (scripts / "config-upgrade.sh").write_text('printf upgraded > "$TEST_UPGRADE_MARKER"\n', encoding="utf-8")

    env = os.environ.copy()
    for key in (
        "DEER_FLOW_CONFIG_PATH",
        "DEER_FLOW_PROJECT_ROOT",
        "DEER_FLOW_HOME",
        "DEER_FLOW_ENV_FILE",
        "DEER_FLOW_STREAM_BRIDGE_REDIS_URL",
        "DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL",
        "UV_EXTRAS",
        "BASH_ENV",
        "ENV",
    ):
        env.pop(key, None)
    project = tmp_path / "external project"
    project.mkdir()
    env["DEER_FLOW_PROJECT_ROOT"] = project.as_posix()
    expected_extras = []
    if config_source in {"project-env", "project-dotenv"}:
        (project / "config.yaml").write_text("models:\n  - use: langchain_ollama:ChatOllama\n", encoding="utf-8")
        expected_extras = ["--extra", "ollama"]
        if config_source == "project-dotenv":
            env.pop("DEER_FLOW_PROJECT_ROOT")
            (checkout / ".env").write_text(f"DEER_FLOW_PROJECT_ROOT={shlex.quote(project.as_posix())}\n", encoding="utf-8")
    elif config_source in {"relative", "relative-shadowed", "relative-missing", "relative-toolchain"}:
        filename = "custom config.yaml"
        if config_source == "relative-shadowed":
            (checkout / ".env").write_text(f"DEER_FLOW_CONFIG_PATH={shlex.quote(filename)}\n", encoding="utf-8")
        else:
            env["DEER_FLOW_CONFIG_PATH"] = filename
        if config_source in {"relative-shadowed", "relative-missing"}:
            (checkout / filename).write_text("database:\n  backend: sqlite\n", encoding="utf-8")
        if config_source != "relative-missing":
            (checkout / "backend" / filename).write_text("database:\n  backend: postgres\n", encoding="utf-8")
            expected_extras = ["--extra", "postgres"]
        if config_source == "relative-toolchain":
            # A fresh lookup from backend/ must never pick its same-named shim.
            for root, command in ((checkout, 'exec "$TEST_PYTHON" "$@"'), (checkout / "backend", "exit 97")):
                python = root / "tool chain" / "python3"
                python.parent.mkdir()
                python.write_text(f"#!/bin/bash\n{command}\n", encoding="utf-8", newline="\n")
                python.chmod(0o755)
    elif config_source == "project-directory":
        (project / "config.yaml").mkdir()
    elif config_source != "missing":
        config = {"explicit": tmp_path / "explicit.yaml", "checkout": checkout / "config.yaml", "legacy": checkout / "backend" / "config.yaml"}[config_source]
        config.write_text("database:\n  backend: sqlite\n", encoding="utf-8")
        if config_source == "explicit":
            env["DEER_FLOW_CONFIG_PATH"] = config.as_posix()

    marker = tmp_path / "upgrade.txt"
    uv_args = tmp_path / "uv-args.txt"
    env.update(TEST_PYTHON=Path(sys.executable).as_posix(), TEST_UPGRADE_MARKER=marker.as_posix(), TEST_UV_ARGS=uv_args.as_posix())
    result = subprocess.run(
        [bash, "-c", _PRELUDE, "startup-config-test", (scripts / "serve.sh").as_posix(), mode],
        cwd=checkout,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    if config_source in {"missing", "project-directory", "relative-missing"}:
        assert "No DeerFlow config file found" in result.stdout
        assert "Stopping all services" not in result.stdout
        assert not marker.exists()
        assert not uv_args.exists()
    else:
        assert "No DeerFlow config file found" not in result.stdout, result.stdout + result.stderr
        assert marker.read_text(encoding="utf-8") == "upgraded"
        assert uv_args.read_text(encoding="utf-8").splitlines() == ["sync", "--locked", "--quiet", "--all-packages", *expected_extras]
        assert "Backend dependency install failed" in result.stdout


@pytest.mark.parametrize("scenario", ["installed", "fresh-checkout", "partial-environment", "persistent-upgrade-error", "skip-install", "skip-install-upgrade-error"])
def test_serve_config_upgrade_ordering(tmp_path: Path, scenario: str) -> None:
    """Retry an early upgrade failure after sync and surface failures without a repair path."""
    bash = require_script_bash()
    checkout = tmp_path / "checkout"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    (checkout / "backend").mkdir()
    (checkout / "frontend").mkdir()
    for name in ("serve.sh", "dotenv_exports.py", "detect_uv_extras.py"):
        shutil.copy2(REPO_ROOT / "scripts" / name, scripts / name)
    (scripts / "nginx-local-conf.sh").write_text("printf 'test-nginx.conf\\n'\n", encoding="utf-8", newline="\n")
    (scripts / "cleanup-containers.sh").write_text("exit 0\n", encoding="utf-8", newline="\n")
    (scripts / "config-upgrade.sh").write_text(
        """
if [ "$TEST_UPGRADE_FAILURE" = always ] || { [ "$TEST_UPGRADE_FAILURE" = before-sync ] && [ ! -f "$TEST_SYNC_SENTINEL" ]; }; then
    printf 'upgrade-error\\n' >> "$TEST_EVENT_LOG"
    exit 42
fi
printf 'upgrade\\n' >> "$TEST_EVENT_LOG"
""",
        encoding="utf-8",
        newline="\n",
    )
    (scripts / "wait-for-port.sh").write_text('printf "start:%s\\n" "$3" >> "$TEST_EVENT_LOG"\nexit 1\n', encoding="utf-8", newline="\n")
    (scripts / "pnpm.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8", newline="\n")
    (checkout / "config.yaml").write_text("database:\n  backend: sqlite\n", encoding="utf-8", newline="\n")

    env = os.environ.copy()
    for key in (
        "DEER_FLOW_CONFIG_PATH",
        "DEER_FLOW_PROJECT_ROOT",
        "DEER_FLOW_HOME",
        "DEER_FLOW_ENV_FILE",
        "DEER_FLOW_GATEWAY_STARTUP_TIMEOUT",
        "DEER_FLOW_STREAM_BRIDGE_REDIS_URL",
        "DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL",
        "UV_EXTRAS",
        "BASH_ENV",
        "ENV",
    ):
        env.pop(key, None)

    event_log = tmp_path / "events.log"
    probe_fail = tmp_path / "probe-fail"
    sync_sentinel = tmp_path / "synced"
    if scenario == "fresh-checkout" or scenario.startswith("skip-install"):
        probe_fail.touch()
    upgrade_failure = {
        "partial-environment": "before-sync",
        "persistent-upgrade-error": "always",
        "skip-install-upgrade-error": "always",
    }.get(scenario, "")

    env.update(
        TEST_PYTHON=Path(sys.executable).as_posix(),
        TEST_EVENT_LOG=event_log.as_posix(),
        TEST_PROBE_FAIL=probe_fail.as_posix(),
        TEST_SYNC_SENTINEL=sync_sentinel.as_posix(),
        TEST_UPGRADE_FAILURE=upgrade_failure,
        DEER_FLOW_HOME=(tmp_path / "runtime").as_posix(),
        DEER_FLOW_PROJECT_ROOT=checkout.as_posix(),
    )

    args = ["--dev", "--skip-install"] if scenario.startswith("skip-install") else ["--dev"]
    result = subprocess.run(
        [bash, "-c", _ORDERING_PRELUDE, "serve-upgrade-ordering-test", (scripts / "serve.sh").as_posix(), *args],
        cwd=checkout,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )

    expected_events = {
        "installed": ["probe", "upgrade", "sync", "start:Gateway"],
        "fresh-checkout": ["probe", "sync", "upgrade", "start:Gateway"],
        "partial-environment": ["probe", "upgrade-error", "sync", "upgrade", "start:Gateway"],
        "persistent-upgrade-error": ["probe", "upgrade-error", "sync", "upgrade-error"],
        "skip-install": ["upgrade", "start:Gateway"],
        "skip-install-upgrade-error": ["upgrade-error"],
    }[scenario]
    assert event_log.read_text(encoding="utf-8").splitlines() == expected_events
    if upgrade_failure == "always":
        assert result.returncode == 42, result.stdout + result.stderr
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Gateway failed to start" in result.stdout, result.stdout + result.stderr


def test_serve_deferred_upgrade_recomputes_extras_and_resyncs(tmp_path: Path) -> None:
    """Deferred upgrade normalizing multi-line flow-style YAML must recompute extras and re-sync backend."""
    import yaml

    bash = require_script_bash()
    checkout = tmp_path / "中文 checkout"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    (checkout / "backend").mkdir()
    (checkout / "frontend").mkdir()
    for name in ("serve.sh", "config-upgrade.sh", "dotenv_exports.py", "detect_uv_extras.py"):
        shutil.copy2(REPO_ROOT / "scripts" / name, scripts / name)
    shutil.copy2(REPO_ROOT / "config.example.yaml", checkout / "config.example.yaml")
    (scripts / "nginx-local-conf.sh").write_text("printf 'test-nginx.conf\\n'\n", encoding="utf-8", newline="\n")
    (scripts / "cleanup-containers.sh").write_text("exit 0\n", encoding="utf-8", newline="\n")
    (scripts / "wait-for-port.sh").write_text('printf "start:%s\\n" "$3" >> "$TEST_EVENT_LOG"\nexit 1\n', encoding="utf-8", newline="\n")
    (scripts / "pnpm.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8", newline="\n")
    (checkout / "config.yaml").write_text(
        "config_version: 1\nsandbox: {use: deerflow.sandbox.local:LocalSandboxProvider}\ndatabase: {\n  backend: postgres\n}\n",
        encoding="utf-8",
        newline="\n",
    )
    original_config = (checkout / "config.yaml").read_bytes()

    uv_bin = tmp_path / "bin"
    uv_bin.mkdir()
    uv_shim = uv_bin / "uv"
    uv_shim.write_text(
        """#!/usr/bin/env bash
if [ "$1" = sync ]; then
    printf '%s\\n' "$*" >> "$TEST_SYNC_LOG"
    touch "$TEST_SYNC_SENTINEL"
    exit 0
fi
if [ "$1" = run ]; then
    if [ ! -f "$TEST_SYNC_SENTINEL" ]; then
        exit 1
    fi
    shift
    if [ "$1" = --no-sync ]; then shift; fi
    if [ "$1" = python ]; then shift; fi
    exec "$TEST_PYTHON" "$@"
fi
exit 1
""",
        encoding="utf-8",
        newline="\n",
    )
    uv_shim.chmod(0o755)

    env = os.environ.copy()
    for key in (
        "DEER_FLOW_CONFIG_PATH",
        "DEER_FLOW_PROJECT_ROOT",
        "DEER_FLOW_HOME",
        "DEER_FLOW_ENV_FILE",
        "DEER_FLOW_GATEWAY_STARTUP_TIMEOUT",
        "DEER_FLOW_STREAM_BRIDGE_REDIS_URL",
        "DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL",
        "UV_EXTRAS",
        "UV_PROJECT",
        "UV_PROJECT_ENVIRONMENT",
        "PYTHON_DOTENV_DISABLED",
        "BASH_ENV",
        "ENV",
    ):
        env.pop(key, None)

    sync_log = tmp_path / "sync.log"
    event_log = tmp_path / "events.log"
    sync_sentinel = tmp_path / "synced"
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("", encoding="utf-8")
    env.update(
        TEST_PYTHON=Path(sys.executable).as_posix(),
        TEST_UV_BIN=uv_bin.as_posix(),
        TEST_SYNC_LOG=sync_log.as_posix(),
        TEST_EVENT_LOG=event_log.as_posix(),
        TEST_SYNC_SENTINEL=sync_sentinel.as_posix(),
        # Exercise the Python-to-Bash path handoff even on UTF-8 hosts.
        PYTHONIOENCODING="ascii",
        DEER_FLOW_ENV_FILE=empty_env.as_posix(),
        DEER_FLOW_HOME=(tmp_path / "runtime").as_posix(),
        DEER_FLOW_PROJECT_ROOT=checkout.as_posix(),
    )

    result = subprocess.run(
        [bash, "-c", _REAL_UPGRADE_PRELUDE, "serve-deferred-extras-test", (scripts / "serve.sh").as_posix(), "--dev"],
        cwd=checkout,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Gateway failed to start" in result.stdout, result.stdout + result.stderr
    assert sync_log.read_text(encoding="utf-8").splitlines() == [
        "sync --locked --quiet --all-packages",
        "sync --locked --quiet --all-packages --extra postgres",
    ]
    assert event_log.read_text(encoding="utf-8").splitlines() == ["start:Gateway"]
    expected_version = yaml.safe_load((checkout / "config.example.yaml").read_text(encoding="utf-8"))["config_version"]
    upgraded = yaml.safe_load((checkout / "config.yaml").read_text(encoding="utf-8"))
    assert (checkout / "config.yaml.bak").read_bytes() == original_config
    assert upgraded["config_version"] == expected_version
    assert upgraded["database"]["backend"] == "postgres"


def test_serve_same_version_flow_style_config_syncs_extras_on_first_pass(tmp_path: Path) -> None:
    """Same-version single-line flow-style YAML must detect extras without relying on upgrade rewrite."""
    import yaml

    bash = require_script_bash()
    checkout = tmp_path / "中文 checkout"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    (checkout / "backend").mkdir()
    (checkout / "frontend").mkdir()
    for name in ("serve.sh", "config-upgrade.sh", "dotenv_exports.py", "detect_uv_extras.py"):
        shutil.copy2(REPO_ROOT / "scripts" / name, scripts / name)
    shutil.copy2(REPO_ROOT / "config.example.yaml", checkout / "config.example.yaml")
    (scripts / "nginx-local-conf.sh").write_text("printf 'test-nginx.conf\\n'\n", encoding="utf-8", newline="\n")
    (scripts / "cleanup-containers.sh").write_text("exit 0\n", encoding="utf-8", newline="\n")
    (scripts / "wait-for-port.sh").write_text('printf "start:%s\\n" "$3" >> "$TEST_EVENT_LOG"\nexit 1\n', encoding="utf-8", newline="\n")
    (scripts / "pnpm.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8", newline="\n")

    current_version = yaml.safe_load((checkout / "config.example.yaml").read_text(encoding="utf-8"))["config_version"]
    original_config = f"config_version: {current_version}\nsandbox: {{use: deerflow.sandbox.local:LocalSandboxProvider}}\ndatabase: {{backend: postgres}}\n"
    (checkout / "config.yaml").write_text(original_config, encoding="utf-8", newline="\n")

    uv_bin = tmp_path / "bin"
    uv_bin.mkdir()
    uv_shim = uv_bin / "uv"
    uv_shim.write_text(
        """#!/usr/bin/env bash
if [ "$1" = sync ]; then
    printf '%s\\n' "$*" >> "$TEST_SYNC_LOG"
    touch "$TEST_SYNC_SENTINEL"
    exit 0
fi
if [ "$1" = run ]; then
    if [ ! -f "$TEST_SYNC_SENTINEL" ]; then
        exit 1
    fi
    shift
    if [ "$1" = --no-sync ]; then shift; fi
    if [ "$1" = python ]; then shift; fi
    exec "$TEST_PYTHON" "$@"
fi
exit 1
""",
        encoding="utf-8",
        newline="\n",
    )
    uv_shim.chmod(0o755)

    env = os.environ.copy()
    for key in (
        "DEER_FLOW_CONFIG_PATH",
        "DEER_FLOW_PROJECT_ROOT",
        "DEER_FLOW_HOME",
        "DEER_FLOW_ENV_FILE",
        "DEER_FLOW_GATEWAY_STARTUP_TIMEOUT",
        "DEER_FLOW_STREAM_BRIDGE_REDIS_URL",
        "DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL",
        "UV_EXTRAS",
        "UV_PROJECT",
        "UV_PROJECT_ENVIRONMENT",
        "PYTHON_DOTENV_DISABLED",
        "BASH_ENV",
        "ENV",
    ):
        env.pop(key, None)

    sync_log = tmp_path / "sync.log"
    event_log = tmp_path / "events.log"
    sync_sentinel = tmp_path / "synced"
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("", encoding="utf-8")
    env.update(
        TEST_PYTHON=Path(sys.executable).as_posix(),
        TEST_UV_BIN=uv_bin.as_posix(),
        TEST_SYNC_LOG=sync_log.as_posix(),
        TEST_EVENT_LOG=event_log.as_posix(),
        TEST_SYNC_SENTINEL=sync_sentinel.as_posix(),
        DEER_FLOW_ENV_FILE=empty_env.as_posix(),
        DEER_FLOW_HOME=(tmp_path / "runtime").as_posix(),
        DEER_FLOW_PROJECT_ROOT=checkout.as_posix(),
    )

    result = subprocess.run(
        [bash, "-c", _REAL_UPGRADE_PRELUDE, "serve-same-version-flow-test", (scripts / "serve.sh").as_posix(), "--dev"],
        cwd=checkout,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Gateway failed to start" in result.stdout, result.stdout + result.stderr
    assert sync_log.read_text(encoding="utf-8").splitlines() == [
        "sync --locked --quiet --all-packages --extra postgres",
    ]
    assert event_log.read_text(encoding="utf-8").splitlines() == ["start:Gateway"]
    assert (checkout / "config.yaml").read_text(encoding="utf-8") == original_config
    assert not (checkout / "config.yaml.bak").exists()
