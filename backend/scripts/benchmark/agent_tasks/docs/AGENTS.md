# Agent Tasks guides

Keep English and Simplified Chinese guides in matching files. The
[overview](../README.md) routes readers by task and module. The
[backend entry point](../../../../docs/AGENT_TASKS.md) preserves inbound links.

- Update both languages in the behavior change. Keep examples, field names
  and expected outcomes aligned. Link translated counterparts directly.
- Give runnable examples a working directory, prerequisites, expected
  evidence and a way to recognize a failed comparison. Test them against
  a clean checkout with private temporary outputs.
- Use the real CLI parser and verify local links. Keep release criteria
  separate from any particular run's measurements.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks.py -k 'guides_are_paired or help_names'
```

[Quick start](../docs/en/quick-start.md) · [Release checks](../docs/en/acceptance.md)
