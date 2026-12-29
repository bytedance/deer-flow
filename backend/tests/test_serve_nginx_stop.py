"""Regression coverage for the ownership checks behind make stop (#3758, #10001)."""

from __future__ import annotations

import os
import shlex
import socket
import subprocess
from pathlib import Path

import pytest
from support.shell import require_script_bash

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVE_SH = REPO_ROOT / "scripts" / "serve.sh"


def _extract_shell_function(name: str) -> str:
    text = SERVE_SH.read_text(encoding="utf-8")
    marker = f"{name}() {{"
    start = text.index(marker)
    depth = 0
    chunks: list[str] = []

    for line in text[start:].splitlines(keepends=True):
        chunks.append(line)
        depth += line.count("{") - line.count("}")
        if depth == 0:
            return "".join(chunks)

    raise AssertionError(f"Could not extract shell function {name}")


def _is_repo_nginx_pid(
    *,
    command: str,
    args: str,
    repo_root: Path | str,
    deerflow_pid: bool = False,
) -> bool:
    bash = require_script_bash()

    function = _extract_shell_function("_is_repo_nginx_pid")
    script = f"""
REPO_ROOT={shlex.quote(str(repo_root))}
DEERFLOW_ROOTS={shlex.quote(str(repo_root))}
FAKE_COMMAND={shlex.quote(command)}
FAKE_ARGS={shlex.quote(args)}
FAKE_DEERFLOW_PID={1 if deerflow_pid else 0}

_is_deerflow_pid() {{
    [ "$FAKE_DEERFLOW_PID" = "1" ]
}}

ps() {{
    case "$*" in
        *"-o comm="*) printf '%s\\n' "$FAKE_COMMAND" ;;
        *"-o args="*) printf '%s\\n' "$FAKE_ARGS" ;;
        *) return 1 ;;
    esac
}}

{function}

_is_repo_nginx_pid 12345
"""
    result = subprocess.run([bash, "-c", script], check=False)
    return result.returncode == 0


def test_repo_nginx_pid_accepts_macos_rewritten_master_command(tmp_path):
    # The simulated macOS ps line embeds POSIX-form paths no matter which host
    # runs this test, so build the fixture with forward slashes explicitly;
    # on Windows a Path would render with backslashes and never match the
    # "$root"/docker/nginx/... pattern the shell function greps for.
    repo_root = (tmp_path / "deer-flow").as_posix()
    nginx_conf = f"{repo_root}/docker/nginx/nginx.local.conf"

    assert _is_repo_nginx_pid(
        command=f"nginx: master process /opt/homebrew/bin/nginx -c {nginx_conf}",
        args=f"nginx: master process /opt/homebrew/bin/nginx -c {nginx_conf} -p {repo_root}",
        repo_root=repo_root,
    )


def test_repo_nginx_pid_accepts_bind_host_rendered_config(tmp_path):
    # With BIND_HOST set, nginx-local-conf.sh starts nginx on temp/nginx.local.conf.
    repo_root = (tmp_path / "deer-flow").as_posix()
    nginx_conf = f"{repo_root}/temp/nginx.local.conf"

    assert _is_repo_nginx_pid(
        command="nginx",
        args=f"nginx: master process nginx -g daemon off; -c {nginx_conf} -p {repo_root}",
        repo_root=repo_root,
    )


def test_repo_nginx_pid_accepts_macos_rewritten_worker_after_repo_check(tmp_path):
    repo_root = tmp_path / "deer-flow"

    assert _is_repo_nginx_pid(
        command="nginx: worker process",
        args="nginx: worker process",
        repo_root=repo_root,
        deerflow_pid=True,
    )


@pytest.mark.parametrize(
    ("command", "args", "deerflow_pid"),
    [
        ("nginx: worker process", "nginx: worker process", False),
        ("python", "python -m nginx /tmp/deer-flow/docker/nginx/nginx.local.conf", True),
    ],
)
def test_repo_nginx_pid_rejects_unowned_or_non_nginx_processes(
    tmp_path,
    command: str,
    args: str,
    deerflow_pid: bool,
):
    assert not _is_repo_nginx_pid(
        command=command,
        args=args,
        repo_root=tmp_path / "deer-flow",
        deerflow_pid=deerflow_pid,
    )


def _run_is_deerflow_pid(*, lsof_output: str = "") -> subprocess.CompletedProcess[str]:
    bash = require_script_bash()

    # Read ./proc instead of /proc, so the fixture works on every host.
    function = _extract_shell_function("_is_deerflow_pid").replace('"/proc/', '"proc/')
    script = f"""
REPO_ROOT=/srv/deer-flow
DEERFLOW_ROOTS=/srv/deer-flow
FAKE_LSOF_OUTPUT={shlex.quote(lsof_output)}

lsof() {{
    [ -n "$FAKE_LSOF_OUTPUT" ] && printf '%s\\n' "$FAKE_LSOF_OUTPUT"
}}

{function}

_is_deerflow_pid 12345
"""
    return subprocess.run([bash, "-c", script], capture_output=True, text=True, check=False)


@pytest.mark.skipif(os.name == "nt", reason="requires Unix domain sockets")
@pytest.mark.parametrize(("lsof_output", "returncode"), [("", 1), ("/srv/deer-flow/logs/gateway.log", 0)])
def test_deerflow_pid_quietly_falls_back_to_lsof_when_environ_cannot_be_opened(tmp_path, monkeypatch, lsof_output: str, returncode: int):
    # Like the environ of an exited process, a bound socket passes -r but
    # cannot be opened. The relative path keeps its name under the OS limit.
    monkeypatch.chdir(tmp_path)
    Path("proc/12345").mkdir(parents=True)
    with socket.socket(socket.AF_UNIX) as environ:
        environ.bind("proc/12345/environ")
        result = _run_is_deerflow_pid(lsof_output=lsof_output)

    assert result.stderr == ""
    assert result.returncode == returncode


@pytest.mark.parametrize(("tagged_root", "returncode"), [("/srv/deer-flow", 0), ("/srv/other", 1)])
def test_deerflow_pid_environ_tag_only_claims_this_checkout(tmp_path, monkeypatch, tagged_root: str, returncode: int):
    monkeypatch.chdir(tmp_path)
    Path("proc/12345").mkdir(parents=True)
    Path("proc/12345/environ").write_bytes(f"PATH=/usr/bin\0DEERFLOW_DAEMON_ROOT={tagged_root}\0".encode())

    result = _run_is_deerflow_pid()

    assert result.stderr == ""
    assert result.returncode == returncode
