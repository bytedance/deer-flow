# Agent Tasks core

Core owns experiment and bundle contracts, stage orchestration, archives and
offline evaluation. Only planning and execution initiate runtime work.
Keep imports light so a worker can load contracts without importing the
orchestrators or terminal code.

- [Interventions](interventions/AGENTS.md) define the change and its comparison
  rules. [Materials](materials/AGENTS.md) bind the prepared inputs to each arm.
  [Evidence](evidence/AGENTS.md) resolves observations and verifies the records.
- Keep input and grader identities separate. Grade both arms from one checked
  task copy. An explicit grader override can change checks on fixed evidence.
- Load selected tasks through the experiment, including on frozen replay.
  Preserve each local input by digest without saving the author's directory.
- Pair against the frozen design. Preserve missing trials and rejected rows
  in the report and use a common eligible set for both arms. Restrict cost
  comparisons to pairs with usable metrics on both sides.
- Cover old and new records with offline round trips. Keep prior seals and
  plans readable without rewriting them.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks.py tests/test_bench_agent_tasks_grade.py -k 'imports_follow or frozen_v2 or report_plans_missing or missing_metrics'
```

[Architecture](../docs/en/arch.md) · [Grading rules](../docs/en/grading.md) · [Read a report](../docs/en/reports.md)
