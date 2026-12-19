# Agent Tasks command line

The parser defines accepted modes. Commands translate arguments into core
operations and route versioned calls to the archive. [Presentation](presentation/AGENTS.md)
owns terminal rendering.

- Keep ordinary outputs and archive event documents distinct. A machine mode
  writes one complete document to stdout. Diagnostics belong on stderr.
- Keep outcomes separate from exit status. A completed grade can have no
  eligible pairs. CI checks the coverage of the specific report it receives.
- Preserve the directory argument through validation, planning, frozen
  execution and repair commands. A YAML path selects the installed catalog.
- Exercise incompatible options, interrupted writes and the published examples
  with the real parser. Preserve the grade ID and task override in suggested
  follow-up commands so a user can reproduce the intended version.

## Verify from the repository root

```sh
cd backend && uv run --offline python -m pytest -q tests/test_bench_agent_tasks.py tests/test_bench_agent_tasks_run.py -k 'cli_exposes or help_names or archive_stages'
```

[CLI reference](../docs/en/cli.md) · [Archives and regrading](../docs/en/archive.md)
