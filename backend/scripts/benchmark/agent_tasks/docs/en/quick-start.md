# Quick start

[All guides](../../README.md) · [简体中文](../cn/quick-start.md)

Run a delivery check, then observe a context change that leaves both scores
unchanged. Use a trusted checkout with Git, Python 3.12, uv and a POSIX shell.
The examples start a local Gateway per trial. You can leave the web stack
stopped. Both use synthetic data without API keys, Docker or PostgreSQL.

## Prepare the backend

Start at the repository root. Installation may contact the package registry.
Continue in `backend/` in the same shell for the remaining steps.

```sh
cd backend
uv sync --locked --group dev
```

## Deliver one file

Create a private archive outside the checkout. The command validates the
task, freezes a plan, runs both arms and writes a grade and a report.

```sh
ARCHIVE=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline smoke --batch smoke --archive "$ARCHIVE"
printf '%s\n' "$ARCHIVE/index.md"
```

Open the printed file and follow the report link for [smoke](../../experiments/smoke.yaml).
Look for **1/1 valid pair**, complete usage for that pair and two passing
trials. Open the grade link and find `delivered`, `parses` and `totals`.
The script presents `outputs/summary.json` with a grand total of 1,400.

The switch changes the deferred-tools policy. There are no MCP tools to
defer here. This is a check of the pipeline and delivery.

## See a difference even when both arms pass

Append a second design to the same archive. The test adapter enables the
reviewed observers for this invocation. It accepts scripted execution only.

```sh
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline compaction-observation --batch smoke --archive "$ARCHIVE"
printf '%s\n' "$ARCHIVE/index.md"
```

Open the new [compaction](compaction.md) report. Expect **2/2 valid pairs**,
two pairs with usage and a zero pass-rate delta. Read the trial checks.

| Task | Control | Treatment |
| --- | --- | --- |
| `compaction-single` | One compaction on turn 3, heading count 0 | One compaction on turn 3, heading count 1 |
| `compaction-none` | `no_events_confirmed` | `no_events_confirmed` |

The heading count shows which instructions reached the summarizer. Both
arms received the same scripted summary. A missing observation would leave
the question unanswered.

## What to keep

Open `reports/<id>/report.md` for the review and the adjacent `report.json`
for automation. Keep the archive private, including the index, prompts,
logs and grade details. A successful command can still leave no eligible
pairs. See [CI integration](ci.md) before using exit codes to approve a change.

If the second command reports `no_provider`, run it with the test adapter
and `PYTHONPATH=.:tests` as shown. To rerun later, create a new archive or
append another design to a healthy one. Each design executes once.

## Bring your own change

For another setting, start with [a standalone YAML](experiments.md). For a new task or a changed script, [build an experiment directory](tasks.md). Both approaches leave the five built-in tasks untouched.

---

[Design an A/B test](experiments.md) · [Read a report](reports.md) · [Troubleshooting and privacy](operations.md)
