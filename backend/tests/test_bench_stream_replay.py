"""Offline checks for Redis replay measurement and comparison."""

import pytest

from scripts.benchmark.stream_replay import bench_redis

pytestmark = pytest.mark.benchmark


def test_replay_bytes_include_only_the_same_subscriber_connections():
    before = [
        {"name": "run", "id": "1", "tot-net-in": "5", "tot-net-out": "50"},
        {"name": "run", "id": "2", "tot-net-in": "7", "tot-net-out": "70"},
    ]
    after = [
        {"name": "other", "id": "3", "tot-net-in": "9999", "tot-net-out": "9999"},
        {"name": "run", "id": "2", "tot-net-in": "11", "tot-net-out": "110"},
        {"name": "run", "id": "1", "tot-net-in": "7", "tot-net-out": "70"},
    ]
    assert bench_redis.bytes_per_round(before, after, "run", 2) == (3, 30)
    with pytest.raises(ValueError, match="connections"):
        bench_redis.bytes_per_round(before, after[:-1], "run", 2)
    legacy = [{"name": "run", "id": "1"}]
    assert bench_redis.bytes_per_round(legacy, legacy, "run", 2) == (None, None)


def test_comparison_pools_samples_and_rejects_mismatched_runs():
    from scripts.benchmark.stream_replay.compare import summarize

    case = {"redis_version": "8", "events": 255, "head_bytes": 0, "subscribers": 8, "rounds": 3}
    first = dict(case, revision="base", samples_ms=[1, 2, 80], redis_input_bytes_per_round=100, redis_output_bytes_per_round=300, redis_main_cpu_ms_per_round=3)
    last = dict(first, samples_ms=[3, 6, 7], redis_output_bytes_per_round=500, redis_main_cpu_ms_per_round=1)
    candidate = dict(first, revision="candidate", samples_ms=[1, 2, 3], redis_output_bytes_per_round=200)
    report = summarize(first, candidate, candidate, last)
    assert report["baseline"]["median_ms"] == 4.5
    assert report["candidate"]["median_ms"] == 2
    assert report["baseline"]["redis_output_bytes_per_round"] == 400
    assert report["baseline"]["redis_main_cpu_ms_per_round"] == 2
    assert report["baseline"]["p95_ms"] == pytest.approx(61.75)
    assert report["baseline"]["p99_ms"] == pytest.approx(76.35)
    assert report["baseline"]["replays_per_second"] == pytest.approx(48_000 / 99)
    with pytest.raises(ValueError):
        summarize(first, candidate, dict(candidate, subscribers=1), last)
    with pytest.raises(ValueError):
        summarize(first, candidate, dict(candidate, samples_ms=[1]), last)
