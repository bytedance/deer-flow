# Agent Tasks environment adapters

Adapters bind a reviewed profile to a private trial, verify resource identity
and reclaim it. Profile declarations live in the [environment catalog](../../environments/AGENTS.md).

- Probe capabilities without allocating a trial environment during assembly.
  Exercise actual startup separately because imports cannot verify mounts or
  service readiness.
- Record intent before resource creation. Verify daemon identity, ownership,
  complete resource IDs, limits and mounts before granting access or cleanup.
  A common name prefix cannot establish ownership.
- Preserve cleanup evidence even when the trial failed. Stop scheduling when
  cleanup remains uncertain. Test timeouts, reused resources and admission
  failures before exercising the optional isolated Docker case.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'docker_preflight or docker_attempt or docker_admission or environment_cleanup'
```

[Environments](../../docs/en/environments.md) · [Troubleshooting and privacy](../../docs/en/operations.md)
