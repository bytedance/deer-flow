# Agent Tasks runtime

The runtime assembles the agent, launches isolated trial processes, drives
the Gateway and collects evidence. [Environment adapters](environments/AGENTS.md)
own the external resource lifecycle. Core decides how to score the result.

- Install the planned settings and materials before the first relevant
  import. Bind each receipt to this trial, thread and run.
- Use the real Gateway and replace model responses at the model boundary in
  offline tests. Verify upload bytes before making a turn visible. A terminal
  turn failure ends the schedule before future inputs are exposed.
- Keep parent ownership of interruption, cleanup, redaction and sealing.
  Publish completion only after evidence is finalized. Changes to retry or
  error handling need a real failed call and a recovered call.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'scripted_experiment_runs or wall_budget_that_ends or recovers_from_a_provider or turn_schedule'
```

[Architecture](../docs/en/arch.md) · [Evidence and observers](../docs/en/evidence.md) · [Troubleshooting and privacy](../docs/en/operations.md)
