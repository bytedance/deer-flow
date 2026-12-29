# Redis stream replay

Measure how long a group of reconnecting subscribers takes to catch up through
`RedisStreamBridge.subscribe`. Use an otherwise idle, disposable Redis server.
Use Redis 8 for byte counts. On servers without per-client network counters
(including Redis 6 and 7), the report includes timings and sets bytes to `null`.

Run from the candidate's `backend/` directory. Point `--baseline` at another
clean checkout's `backend/`. Each checkout uses its own locked environment.
The Redis URL stays out of the report.

```bash
export DEER_FLOW_TEST_REDIS_URL=redis://127.0.0.1:6379/15
for subscribers in 1 8; do
  for size in 0 262144; do
    python scripts/benchmark/stream_replay/compare.py --baseline /path/to/base/backend \
      --subscribers "$subscribers" --head-bytes "$size"
  done
done
```

The synthetic stream starts with an already-consumed event containing
`--head-bytes` ASCII characters (default 262144). Each subscriber resumes
from its ID and verifies `--events` ordered messages (default 255) and END.
The default replay takes four batches of 64. Each invocation uses a fresh key
prefix and cleans it up afterwards.

The runner executes baseline, candidate, candidate, baseline. Each invocation
warms up three times, then times `--rounds` groups (default 25). For each
revision the JSON report pools both runs. Median, P95 and P99 are interpolated
percentiles of whole-group wall times in milliseconds. Throughput counts
completed subscriber replays per second of timed work. For tail measurements
increase `--rounds` and inspect the raw samples. Use zero-length text as a
control and `--events 1` to compare single-batch and multi-batch replay.

The difference in main-thread user and system CPU counters from `INFO CPU`
gives mean Redis CPU milliseconds per group. These counters include background
work and **all clients**. Run on a dedicated instance, with no other traffic.
CPU time and wall time measure different costs and may move independently.

A separate observer uses `CLIENT LIST` to sample only the named subscriber
connections before and after timing. The report gives mean bytes sent and
received by Redis per group. A change in connection IDs invalidates the run.
The benchmark needs `CLIENT SETNAME`, `CLIENT LIST` and `INFO` permissions in
addition to the bridge commands. To measure one checkout, run
`uv run --locked --extra redis python scripts/benchmark/stream_replay/bench_redis.py`.
