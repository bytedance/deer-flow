# Redis stream replay

Measure how long a group of reconnecting subscribers takes to catch up through
`RedisStreamBridge.subscribe`. Use an otherwise idle, disposable Redis server.
The network counters in `INFO stats` cover **all clients and databases**.

From `backend/` in the checkout containing this script, save its absolute path.
Run the same script from `backend/` in each clean checkout being compared so
that `uv` imports that checkout's harness. The Redis URL stays out of the report.

```bash
bench="$PWD/scripts/benchmark/stream_replay/bench_redis.py"
export DEER_FLOW_TEST_REDIS_URL=redis://127.0.0.1:6379/15
for subscribers in 1 8; do
  for size in 0 262144; do
    uv run --locked --extra redis python "$bench" --subscribers "$subscribers" --head-bytes "$size"
  done
done
```

The synthetic stream starts with an already-consumed event containing
`--head-bytes` ASCII characters (default 262144). Each subscriber resumes
from its ID and verifies `--events` ordered messages (default 255) and END.
The default replay takes four batches of 64. Each invocation uses a fresh key
prefix and cleans it up afterwards.

After three warm-ups, the JSON output records the checkout revision, Redis
version, input sizes, wall times and median in milliseconds for `--rounds`
groups (default 25). Compare the average bytes sent **and** received by Redis
per group. These deltas include the amortized cost of one stats query. Sending
the Lua script can increase request size even when it reduces response size.
Use the zero-length case as a control. Timing depends on the host and network.
