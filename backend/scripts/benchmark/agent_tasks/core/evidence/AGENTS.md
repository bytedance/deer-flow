# Agent Tasks evidence

Define versioned evidence requirements, provider selection, record shapes,
manifest verification and read-only access for probes. Collection belongs
in [runtime](../../runtime/AGENTS.md).

- Prefer native files when they meet the requirement. Resolve approved
  observer bindings before assembly for a shared plan across arms.
- Verify membership, identity, caller scope and observation position at
  collection and replay. A content hash alone cannot establish identity.
- Distinguish unavailable, partial and confirmed-empty records. A host event
  count needs independent confirmation because callbacks are asynchronous.
- Keep read paths independent of the Gateway. Test a corrupt trial alongside
  a valid pair so one bad record cannot erase usable results.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_grade.py -k 'evidence_resolution or manifest_verification or unconfirmed_compaction'
```

[Evidence and observers](../../docs/en/evidence.md) · [Compaction](../../docs/en/compaction.md)
