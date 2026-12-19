# Archives and regrading

[All guides](../../README.md) · [简体中文](../cn/archive.md)

Use an archive to review the exact design before running it, keep the execution evidence, and compare new rubrics against the same trials. One design can run once. One run can have many grades. Each grade can have multiple reports.

When you supply an [experiment directory](tasks.md), give Plan and Run the same directory argument. Keep the archive outside it. Executing a frozen design requires the original inputs and matching runner. After execution, Grade and Report can work from the archive alone.

## Freeze a design

From `backend/` after [setup](quick-start.md), create a private directory outside the checkout. Keep redirected output next to the archive. A shell creates output files before running a command and the archive must start empty. Use one writer at a time.

```sh
WORK=$(mktemp -d)
ARCHIVE="$WORK/archive"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks plan smoke --batch pilot --archive "$ARCHIVE" --json > "$WORK/plan.json"
DESIGN_ID=$(uv run --offline python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["design"])' < "$WORK/plan.json")
printf '%s\n' "$ARCHIVE/designs/$DESIGN_ID/experiment.json"
```

Open the printed path before continuing. Check the resolved inputs, model, task and arm order, budget, assemblies, code revision and evidence requirements. This is a saved `pilot` design. A plain preview has its own execution ID and does not save this directory.

### Execute and publish the first grade

Stay in the same shell. These commands consume the saved design without reassembling a fresh plan. The final command names the grade explicitly.

```sh
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks run smoke --from-plan "$ARCHIVE/designs/$DESIGN_ID"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$ARCHIVE/runs/$DESIGN_ID" --archive "$ARCHIVE" --json > "$WORK/grade.json"
GRADE_ID=$(uv run --offline python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["grade"])' < "$WORK/grade.json")
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$ARCHIVE/runs/$DESIGN_ID" --archive "$ARCHIVE" --grade-id "$GRADE_ID"
```

Expect one included pair and both sides passing. An archived command with `--json` returns one document, `{"archive": ROOT, "events": [...]}`. Without it, the archive flow separates stage completion, sample coverage and task results.

## Find the exact files

```text
archive/
  designs/<design-id>/experiment.json
  runs/<design-id>/trials/<task>/<arm>/<rep>/
  grades/<grade-id>/grades.jsonl
  reports/<report-id>/report.json
  reports/<report-id>/report.md
  events/<event-id>/
  analysis/
  conclusions/
  index.json
  index.md
```

- `designs/` holds the plan, arm previews and staged inputs. `runs/` holds the execution copy and trial evidence. The **design ID** names both directories. The **execution ID** inside `experiment.json` binds the recorded evidence. The Run stage also has a separate event ID.
- The **grade ID** selects a set of checks and verdicts. Replacement graders are retained with that grade. The **report ID** selects a rendering of one specific grade. Match `archive.run`, `grade`, `execution_id`, `evidence_sha256` and `grade_sha256` when following the links.
- `events/` stores stage commands with private paths substituted, UTC timing, status, exit and summary streams. Skipped stages have a reason and no process exit. The indexes select the latest successful report for each run and retain earlier references.
- Put supplementary analysis in `analysis/` and human findings in `conclusions/`. Open a saved file to read it. Every archive Grade or Report command appends a version, including `--verbose` and `--markdown`. Ordinary Grade and Report refuse archived runs.

## Regrade without running the agent again

Continue in the same shell. The directory passed to `--tasks` contains **one subdirectory per task**. Use only reviewed inputs and Python code. Start with an unchanged copy to verify that the same evidence gets the same result.

```sh
REVIEW=$(mktemp -d)
cp -R scripts/benchmark/agent_tasks/tasks/deliver-csv-summary "$REVIEW/"
RUN="$ARCHIVE/runs/$DESIGN_ID"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$RUN" --tasks "$REVIEW" --archive "$ARCHIVE" --json > "$WORK/regrade.json"
NEW_GRADE_ID=$(uv run --offline python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["grade"])' < "$WORK/regrade.json")
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$RUN" --archive "$ARCHIVE" --grade-id "$NEW_GRADE_ID" --json > "$WORK/reported.json"
uv run --offline python - "$WORK" <<'PY'
import json
import sys
from pathlib import Path
work = Path(sys.argv[1])
old, new, report = [json.loads((work / name).read_text())["events"][-1]
                    for name in ("grade.json", "regrade.json", "reported.json")]
assert old["grade"] != new["grade"] == report["grade"]
assert old["evidence_sha256"] == new["evidence_sha256"] == report["evidence_sha256"]
assert old["execution_id"] == new["execution_id"] == report["execution_id"]
print(work / "archive" / "reports" / report["id"] / "report.md")
PY
```

The assertion checks for a new grade ID while preserving the execution and evidence. Open both reports. Expect the same passing pair. Each report names the grade it consumed.

### Prove that the rubric can change the result

For this exercise only, make the expected total intentionally wrong in the **temporary copy**. The agent delivered 1,400. The modified rubric asks for 1,401. Keep the run directory untouched.

```sh
uv run --offline python - "$REVIEW/deliver-csv-summary/hidden/expected.json" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
data = json.loads(path.read_text(encoding="utf-8"))
assert data["grand_total"] == 1400
data["grand_total"] = 1401
path.write_text(json.dumps(data), encoding="utf-8")
PY
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$RUN" --tasks "$REVIEW" --archive "$ARCHIVE" --json > "$WORK/changed.json"
CHANGED_ID=$(uv run --offline python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["grade"])' < "$WORK/changed.json")
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$RUN" --archive "$ARCHIVE" --grade-id "$CHANGED_ID"
```

Both arms should now fail only `totals`. The pair still counts. Look for `grader_changed` in the new grade. The older reports still show both passes. Discard the demonstration rubric after the exercise.

For a real correction, review the changed checks against positive and negative examples. A prompt, upload, turn schedule or budget edit changes the input. Grade can flag `task_changed` instead of applying it to old evidence. Plan a new experiment for changed inputs.

## Recover a partial run

- If any trials were recorded, append a grade for the same Run path and a report naming that grade. Preserve any deliberate `--tasks` override. If no trials were recorded, start with a new plan.
- A consumed design cannot be resumed. Freeze a new one to collect missing trials or after [drift](operations.md). The `not_started` field excludes a trial that started but left no record.
- Restore a damaged archive index from a trusted copy before appending. A directory merely named `runs/ID` does not establish archive membership. Evidence frozen by the archive remains protected if the index disappears.
- A closed output pipe may hide the remaining messages. Check stage events and the exit status before retrying. Digests help diagnose accidents. A party that can replace the entire archive can also replace its digests.

---

[Read a report](reports.md) · [CLI reference](cli.md) · [Troubleshooting and privacy](operations.md)
