# CI integration

[All guides](../../README.md) · [简体中文](../cn/ci.md)

Use a nonzero command exit to stop the job. A zero exit only means the stages finished. The job also needs a decision based on the **exact report produced by this invocation**. A completed report may have no comparable pairs.

## Run the repository check

Use a clean checkout after [installing development dependencies](quick-start.md). From `backend/`, run the same [policy](../../../../../tests/support/agent_tasks_ci.py) as the benchmark workflow.

```sh
CI_ARCHIVE=$(mktemp -d)
PYTHONPATH=.:tests uv run --no-sync python -m support.agent_tasks_ci --archive "$CI_ARCHIVE" --expected-head "$(git rev-parse HEAD)"
```

The command prints a small JSON summary with the revision, report IDs, pair counts, cost coverage and template counts. The private archive has the evidence. No paid model, frontend, PostgreSQL or Docker is needed for this smoke job.

| Experiment | Minimum required by this job |
| --- | --- |
| `smoke` | Exactly one delivery pair. Both trials pass |
| `compaction-observation` | Exactly two pairs. All four trials pass with full compaction coverage |
| `compaction-single` in each arm | One observed event at turn 3, one summary call, marker 0 in A and 1 in B |
| `compaction-none` in each arm | `no_events_confirmed`, zero records expected and received, zero summary calls |

For both experiments the job checks the exact task, arm and repetition set, `behavior` triage, no unexpected or excluded rows, complete cost coverage, and aggregate rates of 1 with zero delta. A mismatch rejects the result even if the files are internally consistent.

### Verify one command from a custom job

This example uses the existing policy for `smoke` only. Put it in a shell step configured to stop on error. The JSON file lives outside the empty archive. On a CI runner, supply the checkout SHA from the trusted job context. The local example records it before the run.

```sh
WORK=$(mktemp -d)
ROOT="$WORK/archive"
EXPECTED_HEAD=$(git rev-parse HEAD)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline smoke --batch smoke --archive "$ROOT" --json > "$WORK/result.json"
PYTHONPATH=.:tests uv run --offline python - "$ROOT" "$WORK/result.json" "$EXPECTED_HEAD" <<'PY'
import json
import sys
from pathlib import Path

from support.agent_tasks_ci import verify_pipeline

archive, result, head = sys.argv[1:]
document = json.loads(Path(result).read_text(encoding="utf-8"))
print(json.dumps(verify_pipeline(Path(archive), document, "smoke", head)))
PY
```

`verify_pipeline` knows exactly the two repository examples. Use its identity and consistency checks when writing a policy for a different experiment. Adjust the expected tasks and contrasts deliberately.

## Define a gate for another change

1. **Identify the code.** Confirm the checkout SHA, clean diff, experiment, batch, model and planned tasks. Use the SHA actually checked out. A pull request job may test a synthetic merge commit.
2. **Follow the current events.** Require `validate → plan → run → grade → report`, all complete with successful exits. Confirm the archive root. Link the plan ID to `run.design` and `run.run`. Follow the run event ID, independent `execution_id`, grade ID and report ID. Verify the digests of the four directories against their events.
3. **Read `reports/<report-event-id>/report.json`.** Match `archive.run`, `execution_id`, `evidence_sha256`, `grade`, `grade_sha256`, `report` and `batch`. Check event counts against the saved report. The index and timestamps can identify a later version.
4. **Decide coverage before quality.** Require the expected task × arm × repetition set. Check planned, eligible and cost counts and exclusions. Reject missing evidence and null deltas whenever the comparison is required. Match aggregate rates against individual results.
5. **Specify the expected failures.** For [prompt stability](middleware.md), require both pairs, only `system-stable` failing in each control trial, and two treatment passes. For a PR-specific [directory](tasks.md), pass its path to `pipeline` and check the selected IDs in your own policy. The dedicated smoke verifier accepts only its two fixed designs.
6. **Test the rejection path.** Use disposable fixtures with a wrong revision, stale grade, missing trial, swapped marker direction or inconsistent aggregate. Confirm the policy exits nonzero. Share only reviewed counts and identifiers.

## When GitHub runs it

The [workflow](../../../../../../.github/workflows/backend-benchmark-tests.yml) has a separate 10-minute scripted job and a 20-minute benchmark test job using PostgreSQL 17. Both run for matching non-draft pull requests and pushes to `main` or `*-dev`. The path filter covers benchmark sources, the backend guide, test infrastructure, dependency files, the workflow and five middleware files. Check the actual filter when adding another middleware. Use **Run workflow** for other paths.

Match the workflow's Python and uv versions when investigating a CI-only failure. Run `make test-benchmark` from `backend/` for the broader suite. For its PostgreSQL cases install the driver with `uv sync --locked --group dev --extra postgres` and set `TEST_POSTGRES_URI` to a dedicated test database.

Use read-only repository access and disable persisted checkout credentials. Candidate code, Python probes and tools execute on the runner. Isolate paid or credentialed runs in a separate trusted job. Keep archives, grade rows, prompts, tool output, logs, local paths and raw reports private. The job summary contains only the compact policy result.

---

[Archives and regrading](archive.md) · [Read a report](reports.md) · [Release checks](acceptance.md)
