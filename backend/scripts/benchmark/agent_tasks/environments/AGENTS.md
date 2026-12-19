# Agent Tasks environment profiles

Profiles describe the execution conditions shared by both arms. Define
capabilities and resource limits in a reviewed profile. Lifecycle changes
belong in [the runtime adapters](../runtime/environments/AGENTS.md).

- For an ordinary Python dependency, install it in the trusted image and
  declare its import in the profile. A task requests only what it needs.
  Use functional probes when a successful import cannot establish readiness.
- Keep image construction separate from execution. Verify the resolved
  local images and exercise a real isolated trial after an image change.
- Compare resource variants in separate experiments. Retain the recorded
  configuration for offline reading even after a profile is updated.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'local_environment or python_dependency or docker_probe or replay_rejects_changed_image'
```

[Environments](../docs/en/environments.md) · [Troubleshooting and privacy](../docs/en/operations.md)
