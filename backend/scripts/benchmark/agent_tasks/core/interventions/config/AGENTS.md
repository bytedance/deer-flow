# Configuration and context comparisons

This strategy validates a single differing override and applies both arms
after the task settings. Keep the path representation consistent with the
reader of frozen designs.

- Compare nested keys as path components. A literal dot within a key must
  remain distinguishable from a nested mapping.
- Check both the resolved settings and each task's assembled fingerprint.
  Different references can resolve to the same value. The offline reader
  checks the frozen representation without consulting today's environment.
- Keep runner-owned settings under the shared configuration checks to
  preserve isolation through merges and overrides.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'name_one_value_twice or lever_the_descriptor or runner_owned_settings'
```

[Design an A/B test](../../../docs/en/experiments.md) · [Troubleshooting and privacy](../../../docs/en/operations.md)
