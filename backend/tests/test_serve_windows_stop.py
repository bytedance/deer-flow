"""Regression coverage: `make stop` on Windows/Git Bash.

Git for Windows has no pgrep or lsof, so serve.sh used to enumerate nothing,
print "All services stopped" and leave Gateway/Frontend listening. On the
Windows path stop reads listeners from netstat, command lines from
PowerShell's Win32_Process table, and terminates with taskkill.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from support.shell import require_script_bash

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVE_SH = REPO_ROOT / "scripts" / "serve.sh"

_PRELUDE = r"""
git() {
    printf 'worktree %s\n' "$TEST_MAIN_PATH"
    if [ -n "${TEST_OTHER_PATH:-}" ]; then
        printf 'worktree %s\n' "$TEST_OTHER_PATH"
    fi
}
pgrep() { return 1; }
lsof() { return 1; }
nginx() { return 0; }
sleep() { return 0; }
powershell.exe() {
    if [ "${TEST_POWERSHELL_FAIL:-0}" = 1 ]; then
        return 1
    fi
    cat "$TEST_PS_FILE"
}
netstat() { cat "$TEST_NETSTAT_FILE"; }
taskkill() { printf '%s\n' "$*" >> "$TEST_TASKKILL_LOG"; }
OSTYPE=msys
source "$@"
"""


def _write_crlf(path: Path, lines: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write("\r\n".join(lines) + "\r\n")


def _msys_path(path: Path) -> str:
    """Return `pwd -P` as Git Bash sees it (Windows TEMP maps to /tmp)."""
    bash = require_script_bash()
    result = subprocess.run(
        [bash, "-c", 'cd "$1" && pwd -P', "msys-path", path.as_posix()],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout.strip()


def _checkout_dir(tmp_path: Path) -> tuple[Path, str]:
    checkout = tmp_path / "deer-flow"
    checkout.mkdir(parents=True, exist_ok=True)
    return checkout, _msys_path(checkout)


def _run_stop(
    tmp_path: Path,
    table_rows: list[str],
    netstat_lines: list[str],
    *,
    other_path: str | None = None,
    nginx_pid: int | None = None,
    powershell_fail: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[int]]:
    bash = require_script_bash()
    checkout, repo_posix = _checkout_dir(tmp_path)
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (checkout / "logs").mkdir(exist_ok=True)
    shutil.copy2(SERVE_SH, scripts / "serve.sh")
    (scripts / "cleanup-containers.sh").write_text("exit 0\n", encoding="utf-8", newline="\n")
    if nginx_pid is not None:
        (checkout / "logs" / "nginx.pid").write_text(f"{nginx_pid}\n", encoding="utf-8", newline="\n")

    ps_file = tmp_path / "ps_table.txt"
    netstat_file = tmp_path / "netstat.txt"
    taskkill_log = tmp_path / "taskkill.log"
    _write_crlf(ps_file, table_rows)
    _write_crlf(netstat_file, netstat_lines)

    env = {key: value for key, value in os.environ.items() if key not in {"BASH_ENV", "ENV", "DEER_FLOW_CONFIG_PATH", "DEER_FLOW_PROJECT_ROOT", "DEER_FLOW_HOME"}}
    env.update(
        TEST_MAIN_PATH=repo_posix,
        TEST_PS_FILE=ps_file.as_posix(),
        TEST_NETSTAT_FILE=netstat_file.as_posix(),
        TEST_TASKKILL_LOG=taskkill_log.as_posix(),
        TEST_POWERSHELL_FAIL="1" if powershell_fail else "0",
    )
    if other_path is not None:
        env["TEST_OTHER_PATH"] = other_path
    result = subprocess.run(
        [bash, "-c", _PRELUDE, "windows-stop-test", (scripts / "serve.sh").as_posix(), "--stop"],
        cwd=checkout,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    killed: list[int] = []
    if taskkill_log.exists():
        killed = [int(pid) for pid in re.findall(r"//PID (\d+)", taskkill_log.read_text(encoding="utf-8"))]
    return result, killed


def _row(pid: int, ppid: int, exe: str, cmd: str) -> str:
    return f"{pid}|{ppid}|{exe}|{cmd}"


def test_stop_kills_worktree_owned_processes_and_listeners(tmp_path: Path) -> None:
    _, repo = _checkout_dir(tmp_path)
    table = [
        # Port listener launched through uv/uvicorn.exe (real Windows layout).
        _row(
            41001,
            42000,
            f"{repo}/backend/.venv/Scripts/uvicorn.exe",
            f'"{repo}/backend/.venv/Scripts/python.exe" "{repo}/backend/.venv/Scripts/uvicorn.exe" app.gateway.app:app --host 127.0.0.1 --port 8001',
        ),
        # Unrelated server holding another service port: must survive.
        _row(41002, 1, "/usr/bin/python3", "/usr/bin/python3 -m http.server 3000"),
        # Unrelated process whose arguments happen to contain the pattern.
        _row(41003, 1, "/usr/bin/python3", "python -m pytest -k uvicorn app.gateway.app:app"),
        # next-server child: its own command line has no checkout path, its parent does.
        _row(41004, 41005, "/usr/bin/node", "node next-server"),
        _row(41005, 1, "/usr/bin/node", f"node {repo}/frontend/node_modules/next/dist/bin/next dev --hostname 127.0.0.1"),
        # uv wrapper matching the pattern but not itself under the checkout.
        _row(43000, 1, "/usr/bin/uv", "uv run --no-sync uvicorn app.gateway.app:app"),
    ]
    netstat = [
        "  TCP    127.0.0.1:8001         0.0.0.0:0              LISTENING       41001",
        "  TCP    127.0.0.1:3000         0.0.0.0:0              LISTENING       41002",
        "  TCP    127.0.0.1:8001         127.0.0.1:51000        ESTABLISHED     41099",
    ]

    result, killed = _run_stop(tmp_path, table, netstat)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "✓ All services stopped" in result.stdout
    assert "Reclaiming" not in result.stdout
    assert set(killed) == {41001, 41004, 41005}


def test_stop_names_and_reclaims_a_port_held_by_another_worktree(tmp_path: Path) -> None:
    other = tmp_path / "deer-flow-other"
    other.mkdir()
    other_posix = _msys_path(other)
    table = [
        _row(
            41010,
            1,
            f"{other_posix}/backend/.venv/Scripts/uvicorn.exe",
            f'"{other_posix}/backend/.venv/Scripts/uvicorn.exe" app.gateway.app:app --host 127.0.0.1 --port 8001',
        ),
    ]
    netstat = ["  TCP    127.0.0.1:8001         0.0.0.0:0              LISTENING       41010"]

    result, killed = _run_stop(tmp_path, table, netstat, other_path=other_posix)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Reclaiming port 8001 from another worktree: {other_posix}" in result.stdout
    assert set(killed) == {41010}


def test_stop_keeps_foreign_listener_on_service_port(tmp_path: Path) -> None:
    _, repo = _checkout_dir(tmp_path)
    table = [
        _row(41002, 1, "/usr/bin/python3", "/usr/bin/python3 -m http.server 8001"),
        _row(41003, 1, f"{repo}/backend/.venv/Scripts/python.exe", f'"{repo}/backend/.venv/Scripts/python.exe" -m http.server 3000'),
    ]
    netstat = [
        "  TCP    127.0.0.1:8001         0.0.0.0:0              LISTENING       41002",
        "  TCP    127.0.0.1:3000         0.0.0.0:0              LISTENING       41003",
    ]

    result, killed = _run_stop(tmp_path, table, netstat)

    assert result.returncode == 0, result.stdout + result.stderr
    assert set(killed) == {41003}  # only the checkout-owned listener is stopped


def test_stop_fails_loudly_when_windows_process_table_is_unavailable(tmp_path: Path) -> None:
    result, killed = _run_stop(tmp_path, [], [], powershell_fail=True)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Could not read the Windows process table" in result.stderr
    assert "✓ All services stopped" not in result.stdout
    assert killed == []


@pytest.mark.parametrize(
    ("exe", "cmd", "expected_pid"),
    [
        (
            "C:/nginx/nginx.exe",
            'nginx.exe -g "daemon off;" -c "{repo}/docker/nginx/nginx.local.conf" -p "{repo}"',
            41020,
        ),
        ("/usr/bin/python3", "python3 {repo}/scripts/serve.py", None),
    ],
    ids=["repo-nginx", "owned-non-nginx"],
)
def test_stop_kills_only_repo_nginx_from_pid_file(tmp_path: Path, exe: str, cmd: str, expected_pid: int | None) -> None:
    _, repo = _checkout_dir(tmp_path)
    table = [_row(41020, 1, exe, cmd.replace("{repo}", repo))]

    result, killed = _run_stop(tmp_path, table, [], nginx_pid=41020)

    assert result.returncode == 0, result.stdout + result.stderr
    assert set(killed) == ({expected_pid} if expected_pid else set())


def _extract_shell_function(name: str) -> str:
    text = SERVE_SH.read_text(encoding="utf-8")
    start = text.index(f"{name}() {{")
    depth = 0
    chunks: list[str] = []
    for line in text[start:].splitlines(keepends=True):
        chunks.append(line)
        depth += line.count("{") - line.count("}")
        if depth == 0:
            return "".join(chunks)
    raise AssertionError(f"Could not extract {name}")


def test_windows_path_spellings_of_one_checkout_compare_equal(tmp_path: Path) -> None:
    bash = require_script_bash()
    functions = _extract_shell_function("_win_roots_equal") + "\n" + _extract_shell_function("_win_text_has_root")
    backslash = r"c:\Users\Me\deer-flow"
    script = f"""
{functions}
shopt -s nocasematch
_win_roots_equal {shlex.quote("/c/Users/me/deer-flow")} {shlex.quote("C:/Users/me/deer-flow")} && echo equal-drive
_win_roots_equal {shlex.quote("/c/Users/me/deer-flow")} {shlex.quote(backslash)} && echo equal-backslash
_win_roots_equal {shlex.quote("/c/Users/me/deer-flow")} {shlex.quote("/c/Users/me/deer-flow-notes")} || echo not-equal-sibling
_win_text_has_root {shlex.quote("c:/users/me/deer-flow/backend/.venv/scripts/uvicorn.exe")} {shlex.quote("/c/Users/me/deer-flow")} && echo has-drive-path
_win_text_has_root {shlex.quote("c:/users/me/deer-flow-notes/backend/.venv/uvicorn.exe")} {shlex.quote("/c/Users/me/deer-flow")} || echo rejects-sibling
"""
    # Write to a file: passing `${...//\\//}` through Windows `bash -c` argv
    # lets the C runtime unescape backslashes before bash parses the script.
    script_file = tmp_path / "path_spellings.sh"
    script_file.write_text(script, encoding="utf-8", newline="\n")
    result = subprocess.run([bash, script_file.as_posix()], capture_output=True, encoding="utf-8", check=True)
    assert result.stdout.split() == ["equal-drive", "equal-backslash", "not-equal-sibling", "has-drive-path", "rejects-sibling"]
