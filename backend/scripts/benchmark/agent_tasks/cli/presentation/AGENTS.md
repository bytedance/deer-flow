# Agent Tasks presentation

Render structured results from core. Keep formatting, location hints,
progress sampling and terminal refresh here. The calling command owns exit
status and publication.

- Derive the same denominators from the returned summaries in every display.
  Missing usage is unknown and a measured zero is meaningful.
- Show controlled diagnostics and reviewed identifiers. Keep prompt text,
  arbitrary error payloads and probe details in private evidence files.
- Exercise a terminal and redirected streams. A slow or closed output stream
  must leave evidence collection and archive events intact.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks_grade.py -k 'report_summary or grade_verbose or report_on_a_terminal'
```

[Read a report](../../docs/en/reports.md) · [CLI reference](../../docs/en/cli.md)
