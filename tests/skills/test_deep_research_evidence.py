"""Exercise the public deep-research arithmetic helper through its offline CLI."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "skills/public/deep-research/scripts/check_percent_change.py"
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
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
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
