"""Offline regression tests for scripts/sync_labels.py.

The status glyphs (✓ / ✗) used to crash the sync with UnicodeEncodeError after
`gh label create --force` had already run, on hosts whose stdio encoding cannot
represent them (Windows code pages, POSIX C locale, PYTHONIOENCODING=ascii);
`gh`'s UTF-8 diagnostics were decoded with the host locale instead.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

LIMIT_DESCRIPTION = "中" * 100
LABELS_YAML = f"""\
labels:
  - name: test-label
    color: "#ff0000"
    description: "{LIMIT_DESCRIPTION}"
"""


def test_repository_label_descriptions_fit_github_limit():
    manifest = yaml.safe_load((REPO_ROOT / ".github" / "labels.yml").read_text(encoding="utf-8"))
    for label in manifest["labels"]:
        assert len(str(label.get("description", ""))) <= 100, label["name"]


@pytest.fixture
def script_checkout(tmp_path: Path) -> Path:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (tmp_path / ".github").mkdir()
    (scripts_dir / "sync_labels.py").write_text(
        (REPO_ROOT / "scripts" / "sync_labels.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / ".github" / "labels.yml").write_text(LABELS_YAML, encoding="utf-8", newline="\n")
    return tmp_path


def _stub_gh(tmp_path: Path, body: str) -> Path:
    if os.name == "nt":
        pytest.skip("the stub gh is a POSIX shell script")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


def _run(script_checkout: Path, bin_dir: Path | None, *args: str):
    env = {
        **os.environ,
        "PYTHONIOENCODING": "ascii",
        "PATH": str(bin_dir) if bin_dir else "",
    }
    return subprocess.run(
        [sys.executable, str(script_checkout / "scripts" / "sync_labels.py"), *args],
        cwd=script_checkout,
        env=env,
        capture_output=True,
        check=False,
        timeout=60,
    )


def test_success_path_emits_utf8_glyphs_into_non_utf8_stdout(script_checkout: Path, tmp_path: Path):
    bin_dir = _stub_gh(tmp_path, "exit 0")

    result = _run(script_checkout, bin_dir, "--repo", "octo/demo")

    # Before the fix this crashed with UnicodeEncodeError after the label was
    # already created on GitHub.
    assert result.returncode == 0, result.stderr
    assert "✓ test-label".encode() in result.stdout
    assert "Done — 1 labels in sync.".encode() in result.stdout
    assert b"UnicodeEncodeError" not in result.stderr


def test_gh_failure_decodes_utf8_and_reports_gracefully(script_checkout: Path, tmp_path: Path):
    bin_dir = _stub_gh(tmp_path, "printf '%s\\n' '中文 失败' >&2\nexit 1")

    result = _run(script_checkout, bin_dir, "--repo", "octo/demo")

    # Before the fix the UTF-8 stderr was decoded with the host codec and
    # raised UnicodeDecodeError instead of printing the failure line.
    assert result.returncode == 1, result.stdout
    assert "✗ test-label: 中文 失败".encode() in result.stderr
    assert b"1 label(s) failed to sync" in result.stderr
    assert b"Traceback" not in result.stderr
    assert b"UnicodeDecodeError" not in result.stderr


def test_dry_run_works_under_ascii_stdout(script_checkout: Path):
    # No gh on PATH: the dry run must not invoke it.
    result = _run(script_checkout, None, "--dry-run")

    assert result.returncode == 0, result.stderr
    assert b"[dry-run]" in result.stdout
    assert f"--description {LIMIT_DESCRIPTION}".encode() in result.stdout
    assert "Done — 1 labels in sync.".encode() in result.stdout


@pytest.mark.parametrize("args", [(), ("--dry-run",)], ids=["sync", "dry-run"])
def test_overlong_description_stops_before_first_label(script_checkout: Path, args: tuple[str, ...]):
    labels = LABELS_YAML + f'  - name: too-long\n    description: "{LIMIT_DESCRIPTION}x"\n'
    (script_checkout / ".github" / "labels.yml").write_text(labels, encoding="utf-8", newline="\n")
    bin_dir = _stub_gh(script_checkout, "echo called > gh-called") if not args else None

    result = _run(script_checkout, bin_dir, *args)

    assert not (script_checkout / "gh-called").exists()
    assert b"[dry-run]" not in result.stdout
    assert result.returncode == 1
    assert b"too-long" in result.stderr
    assert b"101" in result.stderr and b"100" in result.stderr
