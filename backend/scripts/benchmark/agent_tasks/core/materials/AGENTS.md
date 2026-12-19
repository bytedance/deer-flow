# Agent Tasks materials

Prepare and verify Git-backed Harness trees and Skill copies. Carry bindings
from planning into both preview and worker startup. Intervention rules decide
which differences are allowed.

- Resolve trusted local Git objects. Validate path containment, regular files
  and content digests before importing code. Verify the actual module origin
  as well as its content because editable imports can bypass a snapshot.
- Keep the runner identity exhaustive for code roots. Bind selected data to
  its own plan instead. Classify new top-level entries in the existing suite.
- Reconstruct frozen material bindings from the saved fields. Regrading uses
  those bindings even if the current checkout has different source material.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks.py tests/test_bench_agent_tasks_run.py -k 'top_level_benchmark or source_snapshot or source_working_tree or source_host_identity'
```

[Architecture](../../docs/en/arch.md) · [Troubleshooting and privacy](../../docs/en/operations.md)
