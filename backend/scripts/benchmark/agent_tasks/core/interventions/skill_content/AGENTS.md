# Public Skill comparisons

The intervention varies a single public Skill body between trusted local
revisions. [Materials](../../materials/AGENTS.md) own the file identities
and installation into each arm.

- Compare metadata and every supporting file before preview. Keep the
  permitted descriptor change narrow so unrelated tools cannot enter an arm.
- Verify the staged files on replay and reported activation on grading.
  Catalog availability alone cannot establish that an agent used the Skill.
- Exercise activation, catalog drift, linked files and a second changed
  file in the existing suite.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'skill_content'
```

[Public Skills](../../../docs/en/skills.md) · [Environments](../../../docs/en/environments.md)
