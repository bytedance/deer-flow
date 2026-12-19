# Agent Tasks experiment definitions

Define the intervention, common conditions and reusable tasks here. Start
from a nearby example and preview the effective difference for every task.

- State what should change and what must stay true in the neighboring case.
  Keep scoring symmetric. Put any expected direction in the acceptance policy.
- Inspect the installed definition after task overrides. A scripted action
  can exercise a code path without establishing that a model would choose it.
- Review each source patch against the pinned baseline. Pass a directory to
  select its local tasks and scripts. Use a standalone YAML file to reuse
  the installed library without changing it.
- Update the bilingual catalog and run the actual comparison. Check the
  targeted failures and both denominators in the new report.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'public_source_comparisons or plan_refuses_unsupported or plan_cli_previews'
```

[Design an A/B test](../docs/en/experiments.md) · [Middleware patches](../docs/en/middleware.md) · [CI integration](../docs/en/ci.md)
