# Agent Tasks interventions

Each kind owns one way to apply a change and one set of rules for reading a
frozen design. The [registry](registry.py) maps trusted kinds to their
planning implementations and versioned validators.

- [Config](config/AGENTS.md) compares resolved overrides. [Source patches](source_patch/AGENTS.md)
  compare resulting modules. [Skill content](skill_content/AGENTS.md) compares
  the body of a public Skill.
- Keep preparation in the planning strategy. Verification checks existing
  inputs so replay cannot silently apply a different change.
- Keep offline validators importable without planners or runtime code. Bind
  new defaults to new plans and retain the original meaning of older ones.
  An archive supplies data and cannot select executable Python by path.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks.py tests/test_bench_agent_tasks_run.py -k 'comparison_v1 or frozen_policy or new_default_keeps'
```

[Architecture](../../docs/en/arch.md) · [Design an A/B test](../../docs/en/experiments.md)
