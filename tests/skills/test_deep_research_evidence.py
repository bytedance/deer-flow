"""Exercise the deep-research evidence workflow through its public CLI and package."""

import json
import re
import subprocess
import sys
from pathlib import Path
from posixpath import normpath
from zipfile import ZipFile

import pytest

SKILL = Path(__file__).resolve().parents[2] / "skills/public/deep-research"
SCRIPT = SKILL / "scripts/check_percent_change.py"


def run_cli(*args, script=SCRIPT):
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-B", str(script), *args],
        capture_output=True,
        encoding="utf-8",
        timeout=15,
    )


def check(**overrides):
    inputs = {
        "baseline": "10",
        "current": "8",
        "baseline_unit": "minutes",
        "current_unit": "minutes",
        "claimed_percent": "-20",
    }
    inputs.update(overrides)
    args = [
        f"--{key.replace('_', '-')}={value}"
        for key, value in inputs.items()
        if value is not None
    ]
    result = run_cli(*args)
    return result, json.loads(result.stdout)


@pytest.mark.parametrize(
    ("baseline", "current", "claimed", "computed", "code"),
    [
        ("10", "8", "-40", "-20", 1),  # RFC: arithmetic error
        ("10", "8", "-20", "-20", 0),  # RFC: correct claim
        ("10", "11", "10", "10", 0),  # RFC: opposing example
        ("10", "11", "-10", "10", 1),  # must not lose the direction
        ("10", "6", "-40", "-40", 0),  # arithmetic alone cannot verify the inputs
        ("10", "10", "0", "0", 0),
        ("3", "2", "-33.33", "-33.33", 0),
        ("200", "201", "0", "0", 0),  # 0.5 rounds to even at zero places
        ("10", "8", "-20.000", "-20.000", 0),
        ("0.000000000001", "0.000000000002", "100", "100", 0),
    ],
)
def test_percentage_change(baseline, current, claimed, computed, code):
    result, review = check(baseline=baseline, current=current, claimed_percent=claimed)
    assert result.returncode == code
    assert review == {
        "arithmetic_status": "match" if code == 0 else "mismatch",
        "computed_percent_change": computed,
        "reported_decimal_places": len(claimed.partition(".")[2]),
    }
    if code:
        assert "mismatch" in result.stderr
    else:
        assert not result.stderr


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"baseline": None}, "baseline is missing"),
        ({"baseline": "0"}, "denominator is zero"),
        ({"baseline": "-1"}, "baseline must be positive"),
        ({"current": None}, "current is missing"),
        ({"claimed_percent": None}, "claimed percent is missing"),
        ({"baseline_unit": None}, "both input units are required"),
        ({"current_unit": "seconds"}, "input units differ"),
        ({"current_unit": "kilograms"}, "input units differ"),
        ({"current": "NaN"}, "finite plain decimal"),
        ({"baseline": "Infinity"}, "finite plain decimal"),
        ({"claimed_percent": "1e1000000"}, "finite plain decimal"),
    ],
)
def test_cannot_recompute(overrides, reason):
    result, review = check(**overrides)
    assert result.returncode == 2
    assert review["arithmetic_status"] == "not_checkable"
    assert reason in review["reason"]
    assert reason in result.stderr
    assert "computed_percent_change" not in review


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--current", "-1e2"],
        ["--current", "-Infinity"],
        ["--current=-1e2"],
        ["--current=-Infinity"],
        ["--current"],
        ["--unknown-option"],
    ],
)
def test_bad_argv_is_machine_readable(bad_args):
    result = run_cli(
        "--baseline",
        "10",
        "--baseline-unit",
        "s",
        "--current-unit",
        "s",
        "--claimed-percent",
        "-20",
        *bad_args,
    )
    assert result.returncode == 2
    review = json.loads(result.stdout)
    assert set(review) == {"arithmetic_status", "reason"}
    assert review["arithmetic_status"] == "not_checkable"
    assert review["reason"]
    assert result.stderr.strip() == f"not_checkable: {review['reason']}"


def test_separate_signed_decimal_and_help_still_work():
    result = run_cli(
        "--baseline",
        "10",
        "--current",
        "-2.5",
        "--baseline-unit",
        "s",
        "--current-unit",
        "s",
        "--claimed-percent",
        "-125",
    )
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    assert json.loads(result.stdout)["arithmetic_status"] == "match"

    help_result = run_cli("--help")
    assert help_result.returncode == 0, help_result.stderr
    assert not help_result.stderr
    assert "--claimed-percent" in help_result.stdout


def test_packaged_reference_has_no_dangling_links_or_answer_key(tmp_path):
    packager = SKILL.parent / "skill-creator/scripts/package_skill.py"
    result = run_cli(str(SKILL), str(tmp_path), script=packager)
    assert result.returncode == 0, result.stdout + result.stderr
    with ZipFile(tmp_path / "deep-research.skill") as archive:
        names = set(archive.namelist())
        assert "deep-research/examples/acceptance.md" not in names
        assert not any(name.startswith("deep-research/evals/") for name in names)
        reference = "deep-research/references/claim-evidence.md"
        content = archive.read(reference).decode("utf-8")
        assert "scripts/check_percent_change.py --baseline" in content
        for target in re.findall(r"\[[^\]]*\]\(([^)]+)\)", content):
            path = target.split("#", 1)[0]
            if path and "://" not in path:
                assert normpath(f"deep-research/references/{path}") in names, target
        assert "deep-research/scripts/check_percent_change.py" in names
    assert (SKILL / "evals/acceptance.md").is_file()
