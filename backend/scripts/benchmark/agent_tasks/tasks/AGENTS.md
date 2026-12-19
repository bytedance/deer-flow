# Agent Tasks scenarios and checks

Tasks own the scenario and arm-independent rubric. Keep the change in the
[experiment](../experiments/AGENTS.md) and model behavior in the
[script](../scripted/AGENTS.md).

- Label synthetic inputs and keep references outside user-visible materials.
  Define checks from observable outcomes. Request additional evidence only
  when native files, events and state are insufficient.
- Include accepted variations and a negative example for each check.
  For small evidence changes, patch the task's reference in the example
  so the changed fact is visible in review. Keep trial records separate.
  A negative case must fail exactly the intended checks. Exercise malformed
  output as a normal failure so a probe exception cannot hide a regression.
- Distinguish delivery from existence and a missed trigger from a behavioral
  failure. A new turn schedule needs a visibility check before and after
  each upload, including an early stop.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_grade.py -k 'committed_task or validate_task or probes_are_tolerant'
```

[Task authoring](../docs/en/tasks.md) · [Evidence and observers](../docs/en/evidence.md) · [Grading rules](../docs/en/grading.md)
