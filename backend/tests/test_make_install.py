"""Exercise Make entry points without installing dependencies or reading local config."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAKE = shutil.which("make")


@pytest.mark.skipif(MAKE is None or os.name == "nt", reason="requires POSIX make")
def test_make_install_runs_precommit_without_uv_tool_bin_on_path(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "tool"
    tool.write_text('#!/bin/sh\nprintf "%s %s\\n" "${0##*/}" "$*" >> "$INSTALL_TRACE"\n', encoding="utf-8")
    tool.chmod(0o755)
    for name in ("uv", "pnpm"):
        (bin_dir / name).symlink_to(tool)

    interpreter = tmp_path / "python with spaces"
    interpreter.symlink_to(sys.executable)
    trace_path = tmp_path / "commands.log"
    env = {**os.environ, "PATH": str(bin_dir), "INSTALL_TRACE": str(trace_path)}
    for directory in ("scripts", "frontend", "backend"):
        (tmp_path / directory).mkdir()
    for name in ("Makefile", "scripts/pnpm.py", "frontend/package.json"):
        shutil.copyfile(REPO_ROOT / name, tmp_path / name)
    result = subprocess.run([MAKE, "install", f"PYTHON={interpreter}"], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    trace = trace_path.read_text(encoding="utf-8").splitlines()
    assert "pnpm install" in trace
    assert "uv tool run pre-commit install --overwrite" in trace


@pytest.mark.skipif(MAKE is None or os.name == "nt", reason="requires POSIX make")
@pytest.mark.parametrize(
    ("directory", "target", "script", "args"),
    [(".", "check-agent-guidance", "check_agent_guidance.py", []), ("frontend", "test", "pnpm.py", ["test"])],
)
def test_make_python_entrypoints_with_spaces(tmp_path: Path, directory: str, target: str, script: str, args: list[str]) -> None:
    cwd = tmp_path / directory
    cwd.mkdir(exist_ok=True)
    shutil.copyfile(REPO_ROOT / directory / "Makefile", cwd / "Makefile")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / script).write_text("import sys\nprint(repr(sys.argv[1:]))\n", encoding="utf-8")
    interpreter = tmp_path / "python with spaces"
    interpreter.symlink_to(sys.executable)

    result = subprocess.run([MAKE, target, f"PYTHON={interpreter}"], cwd=cwd, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == repr(args)
