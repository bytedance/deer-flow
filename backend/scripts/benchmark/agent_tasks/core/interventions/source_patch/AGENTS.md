# Harness source comparisons

This strategy isolates a reviewed change to existing Harness modules on a
single baseline. [Materials](../../materials/AGENTS.md) own the Git tree,
patch application and worker receipts.

- Describe differences using the resulting bytes. The set of paths in the
  two diffs alone can include shared edits.
- Accept matching descriptors when the frozen source policy allows them.
  Verify the actual imports, shared settings and each arm's own preview.
- Prove that the assignment reached the relevant branch with a task check.
  A module receipt establishes origin without proving execution of a line.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'public_source_comparisons or source_patch_scope or source_snapshot'
```

[Middleware patches](../../../docs/en/middleware.md) · [Evidence and observers](../../../docs/en/evidence.md)
