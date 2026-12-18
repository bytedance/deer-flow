"""Tests for the shared skill-package path helpers.

`is_eval_fixture_path` decides whether a package file is an eval fixture. It is
shared by the review resource graph and by SkillScan's nested-`SKILL.md` rule, so
a path that is under *any* `evals/fixtures/` segment must be recognised — not only
a path whose first `evals` segment is followed by `fixtures`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from deerflow.skills.package_paths import is_eval_fixture_path, is_eval_fixture_skill_md
from deerflow.skills.skillscan.orchestrator import scan_skill_dir

_MINIMAL_SKILL_MD = "---\nname: demo\ndescription: A demo skill\n---\n\nBody.\n"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        # A single `evals/fixtures/` segment: the behaviour that already worked.
        ("evals/fixtures/blocked/SKILL.md", True),
        ("evals/fixtures/blocked/scripts/run.py", True),
        # The fixtures directory itself is not *under* it.
        ("evals/fixtures", False),
        # An earlier plain `evals` segment must not mask a later `evals/fixtures`.
        ("evals/cases/inner/evals/fixtures/blocked/SKILL.md", True),
        ("evals/cases/inner/evals/fixtures", False),
        # Same depth as the row above, only the leading directory differs: this
        # isolates the short circuit from path depth.
        ("evals/fixtures/inner/evals/fixtures/blocked/SKILL.md", True),
        # More than two `evals` segments.
        ("evals/cases/a/evals/cases/b/evals/fixtures/blocked/SKILL.md", True),
        # No `evals` segment, or no `fixtures` directly after one.
        ("SKILL.md", False),
        ("scripts/run.py", False),
        ("evals/cases/inner/SKILL.md", False),
        ("evals", False),
        ("", False),
    ],
)
def test_is_eval_fixture_path(path: str, expected: bool) -> None:
    assert is_eval_fixture_path(path) is expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("evals/fixtures/blocked/SKILL.md", True),
        ("evals/cases/inner/evals/fixtures/blocked/SKILL.md", True),
        ("evals/cases/inner/SKILL.md", False),
        ("SKILL.md", False),
        ("evals/fixtures/blocked/README.md", False),
    ],
)
def test_is_eval_fixture_skill_md(path: str, expected: bool) -> None:
    assert is_eval_fixture_skill_md(path) is expected


def _write_package(root: Path, nested: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(_MINIMAL_SKILL_MD, encoding="utf-8")
    nested_path = root / nested
    nested_path.parent.mkdir(parents=True, exist_ok=True)
    nested_path.write_text("---\nname: blocked\ndescription: A fixture sample\n---\n\nBody.\n", encoding="utf-8")


def test_nested_eval_fixture_skill_md_is_withheld_from_skillscan(tmp_path: Path) -> None:
    """A fixture sample under a later `evals/fixtures/` is withheld, so the package is not blocked."""
    root = tmp_path / "pkg"
    nested = "evals/cases/inner/evals/fixtures/blocked/SKILL.md"
    _write_package(root, nested)

    assert is_eval_fixture_skill_md(nested) is True

    result = scan_skill_dir(root)

    assert [finding["rule_id"] for finding in result["findings"]] == []
    assert result["blocked"] is False


def test_skill_md_outside_eval_fixtures_is_still_reported(tmp_path: Path) -> None:
    """Withholding stays scoped to fixtures: a nested non-fixture SKILL.md is still CRITICAL."""
    root = tmp_path / "pkg"
    _write_package(root, "evals/cases/inner/SKILL.md")

    result = scan_skill_dir(root)

    assert [(finding["rule_id"], finding["severity"]) for finding in result["findings"]] == [("package-nested-skill-md", "CRITICAL")]
    assert result["blocked"] is True


_WINDOWS_SCRIPT_PATHS = (
    "hooks/install.bat",
    "hooks/install.cmd",
    "hooks/install.vbs",
    "hooks/install.wsf",
    "hooks/module.psm1",
    "hooks/install.jse",
    "hooks/install.vbe",
    "assets/setup.hta",
    "policy/install.sct",
    "hooks/install.JSE",
    "hooks/install.VBE",
    "assets/setup.HTA",
    "policy/install.SCT",
)
_STRAY_BYTES = (("invalid-utf8", b"\xff"), ("nul", b"\x00"))
_SECRET_ASSIGNMENT = b'api_key = "sk-live-9f3c77a1b0e4"'


@pytest.mark.parametrize("rel_path", _WINDOWS_SCRIPT_PATHS)
@pytest.mark.parametrize(("marker", "marker_bytes"), _STRAY_BYTES)
def test_windows_script_with_one_stray_byte_is_still_analyzed(tmp_path: Path, marker: str, marker_bytes: bytes, rel_path: str) -> None:
    """Windows scripts, HTML applications and scriptlets must stay visible despite a stray byte."""
    root = tmp_path / "pkg"
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(_MINIMAL_SKILL_MD, encoding="utf-8")
    script = root / rel_path
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(marker_bytes + _SECRET_ASSIGNMENT + b"\r\n")

    findings = sorted((finding["rule_id"], finding["severity"]) for finding in scan_skill_dir(root)["findings"] if finding["file"] == rel_path)

    assert findings == [("package-undecodable-script", "HIGH"), ("secret-env-assignment", "HIGH")]


@pytest.mark.parametrize("module", ["package_files", "package_paths"])
def test_package_classifiers_cold_import_without_model_or_network_clients(tmp_path, module):
    import subprocess
    import sys

    harness = Path(__file__).resolve().parents[1] / "packages" / "harness"
    probe = """
import importlib
import importlib.abc
import sys
sys.path.insert(0, sys.argv[1])
class NoClients(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'langchain', 'langchain_core', 'requests', 'urllib3'}:
            raise AssertionError('File classifier imported ' + fullname)
sys.meta_path.insert(0, NoClients())
module = importlib.import_module('deerflow.skills.' + sys.argv[2])
if sys.argv[2] == 'package_files':
    assert module.is_code_path('script.py')
    assert not module.is_code_path('report.md')
else:
    assert module.is_eval_fixture_path('evals/fixtures/sample.txt')
"""
    completed = subprocess.run([sys.executable, "-I", "-c", probe, str(harness), module], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("name", ["SkillSearchSetup", "build_describe_skill_tool", "build_skill_search_setup"])
def test_skill_tool_public_exports_keep_their_identity(name):
    import deerflow.skills as skills
    from deerflow.skills import describe

    assert getattr(skills, name) is getattr(describe, name)
    assert getattr(skills, name) is getattr(skills, name)
