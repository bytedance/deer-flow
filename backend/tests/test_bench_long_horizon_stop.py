"""Offline benchmark coverage for the long-horizon stop diagnostics."""

import pytest

from scripts.benchmark.long_horizon_stop import run_matrix

pytestmark = pytest.mark.benchmark


def test_long_horizon_probe_distinguishes_step_exhaustion_from_stalled_results():
    report = run_matrix()
    short, complete, *stalled = report["results"]
    assert short["stop_reason"] == "recursion_capped"
    assert 0 < short["last_progress_call"] == short["tool_executions"] < report["planned_tool_rounds"]
    assert complete["stop_reason"] == "completed"
    assert complete["last_progress_call"] == complete["tool_executions"] == report["planned_tool_rounds"]
    assert [row["recursion_limit"] for row in stalled] == [short["recursion_limit"], complete["recursion_limit"]]
    for row in stalled:
        assert row["stop_reason"] == "loop_capped"
        assert row["tool_executions"] == report["loop_detection"]["hard_limit"] - 1
        assert row["last_progress_call"] == row["highest_step"] == 1
