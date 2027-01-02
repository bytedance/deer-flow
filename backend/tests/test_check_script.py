from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECK_SCRIPT_PATH = REPO_ROOT / "scripts" / "check.py"
PNPM_SCRIPT_PATH = REPO_ROOT / "scripts" / "pnpm.py"


def _load_script(path: Path, name: str):
    assert path.exists(), f"{path} must exist"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_find_pnpm_command_prefers_resolved_executable(monkeypatch):
    pnpm_script = _load_script(PNPM_SCRIPT_PATH, "deerflow_pnpm_script_direct")

    def fake_which(name: str) -> str | None:
        if name == "pnpm":
            return r"C:\Users\tester\AppData\Roaming\npm\pnpm.CMD"
        if name == "pnpm.cmd":
            return r"C:\Users\tester\AppData\Roaming\npm\pnpm.cmd"
        return None

    monkeypatch.setattr(pnpm_script.shutil, "which", fake_which)

    expected_path = r"C:\Users\tester\AppData\Roaming\npm\pnpm.cmd" if pnpm_script.os.name == "nt" else r"C:\Users\tester\AppData\Roaming\npm\pnpm.CMD"
    assert pnpm_script.find_pnpm_command() == [expected_path]


def test_find_pnpm_command_falls_back_to_corepack(monkeypatch):
    pnpm_script = _load_script(PNPM_SCRIPT_PATH, "deerflow_pnpm_script_corepack")

    def fake_which(name: str) -> str | None:
        if name == "corepack":
            return r"C:\Program Files\nodejs\corepack.exe"
        return None

    monkeypatch.setattr(pnpm_script.shutil, "which", fake_which)

    assert pnpm_script.find_pnpm_command() == [
        r"C:\Program Files\nodejs\corepack.exe",
        "pnpm",
    ]


def test_find_pnpm_command_falls_back_to_corepack_cmd(monkeypatch):
    pnpm_script = _load_script(PNPM_SCRIPT_PATH, "deerflow_pnpm_script_corepack_cmd")

    def fake_which(name: str) -> str | None:
        if name == "corepack":
            return None
        if name == "corepack.cmd":
            return r"C:\Program Files\nodejs\corepack.cmd"
        return None

    monkeypatch.setattr(pnpm_script.shutil, "which", fake_which)

    assert pnpm_script.find_pnpm_command() == [
        r"C:\Program Files\nodejs\corepack.cmd",
        "pnpm",
    ]


def test_check_script_uses_shared_pnpm_runner():
    check_script = CHECK_SCRIPT_PATH.read_text(encoding="utf-8")

    assert 'Path(__file__).resolve().with_name("pnpm.py")' in check_script


def test_check_script_resolves_runner_paths_independently_of_cwd(monkeypatch):
    # Reproduce invoking the entry point with a relative script path from the
    # repository root. Before the fix, `__file__` stayed relative and the
    # runner became `scripts/pnpm.py`, which later broke after cwd changed.
    monkeypatch.chdir(REPO_ROOT)
    check_script = _load_script(Path("scripts/check.py"), "deerflow_check_script_paths")

    assert check_script.PNPM_SCRIPT_PATH == PNPM_SCRIPT_PATH
    assert check_script.PNPM_SCRIPT_PATH.is_absolute()
    assert check_script.FRONTEND_DIR == REPO_ROOT / "frontend"
    assert check_script.FRONTEND_DIR.is_absolute()


def test_check_script_preserves_runner_failure_diagnostics(monkeypatch):
    check_script = _load_script(CHECK_SCRIPT_PATH, "deerflow_check_script_failure")
    call_kwargs = {}

    def fake_run(*args, **kwargs):
        call_kwargs.update(kwargs)
        return subprocess.CompletedProcess(
            args=["python", "pnpm.py", "-v"],
            returncode=42,
            stdout="partial pnpm output\n",
            stderr="Error: pnpm command failed with exit status 42.\n",
        )

    monkeypatch.setattr(check_script.subprocess, "run", fake_run)

    assert check_script.run_pnpm_version() == (
        None,
        False,
        "Error: pnpm command failed with exit status 42.\npartial pnpm output",
    )
    assert call_kwargs["cwd"] == REPO_ROOT / "frontend"


def test_check_script_preserves_corepack_resolution_hint(monkeypatch):
    check_script = _load_script(CHECK_SCRIPT_PATH, "deerflow_check_script_corepack")

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=["python", "pnpm.py", "-v"],
            returncode=0,
            stdout="10.26.2\n",
            stderr="Using pnpm via Corepack.\n",
        )

    monkeypatch.setattr(check_script.subprocess, "run", fake_run)

    assert check_script.run_pnpm_version() == ("10.26.2", True, None)


def test_check_status_labels_corepack_fallback(monkeypatch, capsys):
    check_script = _load_script(CHECK_SCRIPT_PATH, "deerflow_check_script_status")

    monkeypatch.setattr(check_script.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(
        check_script,
        "run_command",
        lambda command: {
            "node": "v22.0.0",
            "uv": "uv 0.11.31",
            "nginx": "nginx/1.31.3",
        }[command[0]],
    )
    monkeypatch.setattr(
        check_script,
        "run_pnpm_version",
        lambda: ("10.26.2", True, None),
    )

    assert check_script.main() == 0
    assert "OK pnpm 10.26.2 (via Corepack)" in capsys.readouterr().out


def test_check_fails_when_nginx_version_command_fails(monkeypatch, capsys):
    script = _load_script(CHECK_SCRIPT_PATH, "check_nginx_failure")
    monkeypatch.setattr(script.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(script, "run_pnpm_version", lambda: ("10.26.2", False, None))
    monkeypatch.setattr(script, "run_command", lambda cmd: {"node": "v22.0.0", "uv": "uv 0.11.31", "nginx": None}[cmd[0]])

    assert script.main() == 1
    assert "nginx -v" in capsys.readouterr().out


def test_old_node_check_suggests_a_version_manager_command(monkeypatch, capsys):
    check_script = _load_script(CHECK_SCRIPT_PATH, "deerflow_check_script_old_node")
    monkeypatch.setattr(check_script.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(
        check_script,
        "run_command",
        lambda command: {"node": "v20.19.5", "uv": "uv 0.9.0", "nginx": "nginx/1.31.3"}[command[0]],
    )
    monkeypatch.setattr(check_script, "run_pnpm_version", lambda: ("10.26.2", True, None))

    assert check_script.main() == 1
    assert "nvm install 22 && nvm use 22" in capsys.readouterr().out


@pytest.mark.parametrize("host_encoding", ["ascii", "cp936"])
def test_check_decodes_tool_output_as_utf8(monkeypatch, host_encoding):
    script = _load_script(CHECK_SCRIPT_PATH, "check_utf8_tool")
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: host_encoding)
    text = "✓ 检查完成"
    code = f"import sys; sys.stdout.buffer.write({text.encode('utf-8')!r})"
    assert script.run_command([sys.executable, "-c", code]) == text


@pytest.mark.parametrize("host_encoding", ["ascii", "cp936"])
def test_check_preserves_unicode_pnpm_error(tmp_path, monkeypatch, host_encoding):
    script = _load_script(CHECK_SCRIPT_PATH, "check_utf8_pnpm")
    runner = tmp_path / "pnpm.py"
    diagnostic = "✗ 无法运行 pnpm"
    runner.write_text(f"import sys\nprint({ascii(diagnostic)}, file=sys.stderr)\nsys.exit(7)\n", encoding="utf-8")
    monkeypatch.setattr(script, "PNPM_SCRIPT_PATH", runner)
    monkeypatch.setattr(script, "FRONTEND_DIR", tmp_path)
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: host_encoding)
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")
    assert script.run_pnpm_version() == (None, False, diagnostic)


def test_check_replaces_invalid_tool_output_bytes():
    script = _load_script(CHECK_SCRIPT_PATH, "check_invalid_tool_bytes")
    assert script.run_command([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'v22.0.0\\xff')"]) == "v22.0.0\ufffd"


@pytest.fixture
def check_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "checkout"
    scripts_dir = checkout / "scripts"
    scripts_dir.mkdir(parents=True)
    (checkout / "frontend").mkdir()
    for name in ("check.py", "pnpm.py"):
        shutil.copyfile(REPO_ROOT / "scripts" / name, scripts_dir / name)
    return checkout


def _run_check(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items() if not name.startswith("DEER_FLOW_") and name not in {"PYTHONPATH", "PYTHONHOME"}}
    return subprocess.run(
        [sys.executable, str(checkout / "scripts" / "check.py"), *args],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )


def test_help_prints_usage_without_running_the_check(check_checkout: Path):
    result = _run_check(check_checkout, "--help")

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout
    assert "Checking Required Dependencies" not in result.stdout


def test_unknown_flag_exits_2_with_usage_error(check_checkout: Path):
    result = _run_check(check_checkout, "--verbos")

    assert result.returncode == 2
    assert "unrecognized arguments: --verbos" in result.stderr
    assert "Checking Required Dependencies" not in result.stdout


def test_no_arguments_still_runs_the_check(check_checkout: Path):
    result = _run_check(check_checkout)

    # The disposable checkout inherits this host's toolchain, so the probes may
    # pass or fail; either exit code must still come with the normal report.
    assert result.returncode in (0, 1), result.stderr
    assert "Checking Required Dependencies" in result.stdout
