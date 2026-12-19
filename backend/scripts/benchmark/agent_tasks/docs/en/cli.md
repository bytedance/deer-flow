# CLI reference

[All guides](../../README.md) · [简体中文](../cn/cli.md)

Run from `backend/` after [setup](quick-start.md). `EXP` is a built-in name, a YAML file using the built-in catalog, or a [directory with local inputs](tasks.md). Use the ordinary module for native evidence. For scripted examples needing test observers, use `PYTHONPATH=.:tests` and `-m support.agent_tasks_offline` for planning and execution.

```sh
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks --help
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report --help
```

## Choose an output layout

| Command | Ordinary directory | Versioned archive |
| --- | --- | --- |
| `validate-tasks [ID ...]` | Check the named built-in tasks, all five by default | `pipeline` validates its selection |
| `validate-tasks --experiment EXP` | Validate exactly the selected tasks, including local fixtures. Omit positional IDs | Plan also checks scripts and assembles both arms |
| `plan EXP` | Preview. Optional `--out DIR` saves plan files | `--archive ROOT --batch BATCH` freezes a design |
| `run EXP` | `--out DIR` builds a new plan and executes it | `--from-plan ROOT/designs/ID` consumes that design once |
| `grade DIR` | Write or replace `DIR/grades.jsonl` | Use `ROOT/runs/ID` as DIR and `--archive ROOT` to append a grade |
| `report DIR` | Write `DIR/report.json` and `DIR/report.md` | Use `ROOT/runs/ID` and `--archive ROOT --grade-id G` to append a report |
| `pipeline EXP` | Requires an archive | `--archive ROOT --batch BATCH` runs all five stages |

Choose `smoke`, `pilot` or `formal` for `BATCH`. A run that can call a provider requires `--live` on `run` or `pipeline`. The test adapter refuses live execution. See [operations](operations.md) before using any credentials.

### Run each ordinary command

```sh
OUT=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks validate-tasks
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks plan smoke
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks run smoke --out "$OUT/smoke"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$OUT/smoke"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$OUT/smoke"
```

Use separate new or empty paths for `plan --out` and `run --out`. A saved ordinary preview cannot be passed to `--from-plan`. For review and exact replay use [the archive procedure](archive.md). Read a published report directly to avoid writing a new version.

## Read the progress display

Progress goes to stderr and results to stdout. A terminal updates in place. Logs and `TERM=dumb` get plain lines. A short phase can finish between samples. Machine output suppresses progress. Diagnostics may still appear on stderr.

- **Plan** previews one agent per task and arm, with zero trial executions. The summary lists the setting, changed files, differing descriptor paths, fingerprints across arms, profile and effective model mode. `inherited` denotes an absent override. Non-numeric values other than booleans and null are hidden. An allowed source comparison may have matching assemblies.
- **Run** counts repetitions too. One task repeated twice needs two assemblies and four trials. The display samples `progress.json`, shows the phase, turn and up to four recent trials, and estimates time after two records excluding planning. Each recorded interruption or error counts toward progress. The final fingerprint line checks each trial against **its own preview**. Completed execution establishes that evidence was collected. Grade decides task success.
- **Grade** counts discovered directories, including broken ones. Check missing and extra directories separately. `Found` can equal `Planned` while a trial is missing. Even verified seals can leave too little evidence. A shared failed check across arms does not identify its cause.
- **Report** verifies each row against sealed files when a plan is available. Inspect coverage, observations, discordant pairs and caveats. The short view shows up to three examples per direction. `--verbose` adds task comparisons, exclusions, rejected rows, manifest gaps and sensitivity to unclassified errors.

## Select machine output

| Mode | Document on stdout |
| --- | --- |
| Ordinary `plan --json` | Full experiment record |
| Ordinary `run --json` | Execution summary with counts and issues |
| Ordinary `grade --json` | Grading summary. Individual verdicts remain in `grades.jsonl` |
| Ordinary `report --json` | Full `report.json` |
| Archive commands with `--json`, including `pipeline` | One object with `archive` and ordered `events` |
| `report --markdown` | The Markdown document written by this call, also with an archive |

`grade` accepts `--json` or `--verbose`. `report` accepts one of `--json`, `--markdown` and `--verbose`. `--tasks DIR` on Grade selects a reviewed replacement task library.

- Run exposes `planned`, `started`, `recorded`, `not_started`, `interrupted`, `overall`, `arms`, `fingerprints` and `issues`. Check `usage_complete` alongside `total_tokens`. `>=` denotes a lower bound in text and `N/A` denotes unavailable data. Raw totals cover all recorded trials.
- Grade exposes `experiment`, `out`, `grades_file`, `has_plan`, `planned`, `found`, `missing`, `unplanned`, `verified`, `unverified`, `passed`, `failed`, `unscored`, `arms`, `checks_passed` and `checks_run`. Check `grader_source` (`staged`, `override` or `library`), `tasks_dir`, `grader_changed`, `task_changed`, `task_changed_during_grading`, `issues` and `stray_directories`.
- Without a plan the experiment, planned, missing, unplanned and verified counts or identities are null. Grade cannot verify the execution. In human output Run and Grade show up to five issues. Use `grade --verbose` for the complete list of flags, check IDs, kinds, receipts and grader digests. Check details and exception messages stay in the private grade file.

## Act on the exit code

| Code | Meaning and next step |
| --- | --- |
| `0` | Command completed. Run may be partial, every grade may be unscored or zero pairs may remain. Apply [CI checks](ci.md) |
| `1` | Failed self-check, execution or I/O failure, or only Harness errors in a run. Inspect stage events and logs |
| `2` | Invalid arguments, rejected inputs or malformed plan or grade rows. Correct the input before retrying |
| `130` | Interrupted. Inspect saved records and stage status |

An absent run, no trials or a bad grader directory leaves previous grades intact. Ordinary Grade replaces the file atomically at the end. Report refuses malformed inputs before saving. An interrupt while writing can leave its two files out of step. Rerun ordinary Report or append a report for the same archive grade. If only the summary was interrupted, inspect the saved files first.

---

[Archives and regrading](archive.md) · [Python API](python.md) · [Troubleshooting and privacy](operations.md)
