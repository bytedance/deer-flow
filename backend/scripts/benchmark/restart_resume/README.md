# Offline restart and resume

From `backend/`:

```sh
uv run python -m scripts.benchmark.restart_resume > resume.json
uv run pytest -q tests/test_bench_restart_resume.py
```

A scripted lead agent answers a synthetic timetable question. The first
process calls the real Gateway through TestClient, pauses after the tools
node and exits cleanly. A fresh process opens the same SQLite database
(full checkpoints), reads the thread state and posts `input: null` to resume.
It receives the thread ID, not a copy of the previous conversation.
The model echoes the time it sees in the restored tool result.

A successful run status alone does not prove that work resumed. The case
checks the saved prompt, call and result, the identity and contents of the
reopened checkpoint, the single appended answer and the two run records.
Both Gateway lifetimes must finish sandbox cleanup successfully.
The tool records each lookup independently, so a retry cannot hide behind
a deduplicated message. Both processes use a disposable local home. No
provider, network listener or credentials are needed.

The JSON report contains the checks, lookup count, Git revision (or
`unknown` outside a Git checkout) and hashes of the runner, config, fixture
and prompt. The command exits nonzero on a failed check or execution error.
This case does not cover a crash during tool execution, a scheduled run,
or a subagent batch.
