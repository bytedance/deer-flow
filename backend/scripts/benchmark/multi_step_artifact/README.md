# Multi-step artifact evaluation

The offline [#7884](https://github.com/bytedance/deer-flow/issues/7884) case
runs a scripted model through an in-process Gateway, SQLite, and the local
sandbox. It writes a synthetic workshop notice, reads the draft, changes the
day with `str_replace`, then calls `present_files`. No server, provider, or
downloaded dataset is needed. It checks the runtime, not model quality.

From `backend/`:

```sh
uv run --locked python -m scripts.benchmark.multi_step_artifact --output /tmp/artifact-report.json
uv run --locked pytest -q tests/test_bench_multi_step_artifact.py
```

A successful run alone does not guarantee the user got the revision. The JSON
report separates five checks:

- **Run:** the Gateway recorded success.
- **Trajectory:** the persisted messages pair each call with its successful
  result, in order, and the read returned the original draft. If the message
  page is incomplete, this check fails with `trajectory_error: run_messages_truncated`.
- **Delivery:** both the final checkpoint and the host's `run.delivery`
  receipt identify the requested file.
- **Outcome:** downloading that file through the artifact API returns the
  revised bytes, not the draft.
- **Cleanup:** the Gateway completed sandbox-provider shutdown successfully.

The command exits 0 only when all checks pass. The report includes the Git
revision (`source_revision` is `null` if unavailable) and hashes of the runner,
config, fixture, prompt and download.
The temporary Gateway state and files are discarded.
