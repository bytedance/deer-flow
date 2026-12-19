# Agent Tasks model scripts

A script supplies deterministic model responses for a single task in both
arms. The [runtime](../runtime/AGENTS.md) executes real tools and persists
the result. Keep all judgments in the [task](../tasks/AGENTS.md).

- Keep step progression independent of the setting being compared. Use
  ledger positioning when a middleware can remove earlier responses.
- Exercise retries with an explicit failure followed by recovery. Check
  the attempt sequence and final state so a repeated request cannot silently
  advance a step.
- Keep summarizer answers independent of lead steps. Count template markers
  only in a recognized instruction prefix. Treat a missing count as unknown.
- Provide synthetic values and avoid claims about live model quality or cost.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'scripted_model or scripted_ledger or scripted_summary'
```

[Scripted models](../docs/en/scripts.md) · [Compaction](../docs/en/compaction.md)
