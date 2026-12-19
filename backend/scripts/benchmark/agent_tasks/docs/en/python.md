# Python API

[All guides](../../README.md) · [简体中文](../cn/python.md)

Import the [public core API](../../core/__init__.py) to orchestrate an ordinary local output directory in a Python program. For a versioned archive and its stage events use [the archive commands](archive.md). No CLI formatting code is needed in a Python caller.

## Run the offline pipeline

After [setup](quick-start.md), start `PYTHONPATH=. uv run --offline python` from `backend/` and run these statements. They create a fresh private directory and start local Gateway workers.

```python
from pathlib import Path
from tempfile import mkdtemp

from scripts.benchmark.agent_tasks import core

spec = core.load_experiment(core.resolve_experiment("smoke"))
tasks = spec.load_tasks()
out = Path(mkdtemp(prefix="agent-tasks-"))
events = []

preview = core.plan_experiment(spec, tasks, progress=events.append)
records = core.run_experiment(spec, tasks, out=out, progress=events.append)
run_summary = core.summarize_run(out, records)
grades, grade_summary = core.grade_with_summary(out, progress=events.append)
report = core.build_report(out, progress=events.append)

assert len(records) == len(grades) == 2
assert grade_summary.data()["passed"] == 2
assert report["paired"]["pairs"] == report["paired"]["cost_pairs"] == 1
assert report["experiment"]["execution_id"] != preview.execution_id
print(out / "report.md")
```

The preview is optional. It assembles the agents without provider calls. `run_experiment` creates its **own** plan and returns `TrialRecord` objects in execution order. Use a new or empty `out`. A provider experiment requires explicit `live=True`. The [privacy and cost limits](operations.md) still apply.

For the [standalone walkthrough](tasks.md), replace `"smoke"` with the path to the experiment directory. Keep `spec.load_tasks()` so Plan and Run use the same local inputs and scripts. A plain `core.load_tasks(spec.tasks)` always reads the installed library.

## Select the return value you need

| Call | Result and side effects |
| --- | --- |
| `resolve_experiment`, `load_experiment`, `spec.load_tasks()` | Select a name, standalone YAML or directory, then load the matching library. `core.load_tasks(ids, tasks_dir=...)` also supports an explicit library |
| `plan_experiment` | Return an `ExperimentRecord`. Optional `out=` saves preview files. `scripts_dir=` selects script sources for planning and is also available on Run |
| `summarize_run(out, records)` | Read the saved plan and compute execution counts and token totals. These include ungraded records |
| `grade_experiment(out)` | Return verdicts and write `grades.jsonl`, including an empty file when there are no trials |
| `grade_with_summary(out)` | Grade once and return the same verdicts with `GradeSummary`. By default an empty trial listing leaves prior grades alone. `data()` provides the JSON-ready summary |
| `build_report(out)` | Return a dictionary and write `report.json` and `report.md` from the saved grades |

Pick one grading function for each evaluation. Both accept `tasks_dir=` to select a reviewed replacement grader and `progress=` for callbacks. A different grader must still describe the same inputs. An execution status of `completed` alone is insufficient for a passing verdict.

## Observe progress

Continue with the list collected above. Print only selected fields from this trusted local run.

```python
for event in events:
    if event.phase == "trial_finished":
        record = event.record
        assert record is not None
        print(record.task_id, record.arm, record.rep, record.status)
    elif event.phase == "report_verifying":
        print(event.current, event.total)
```

[Callbacks](../../core/progress.py) run synchronously. Keep them short. Ordinary callback exceptions are ignored so a display failure cannot end the experiment. Put mandatory assertions outside the callback. Do not expose entire plan or trial records in job logs.

- `planned` carries the execution plan. `trial_finished` carries the record after the parent seals the evidence. On interruption the runner delivers the recorded trial before re-raising `KeyboardInterrupt`.
- Grading events contain the phase, experiment name, directory key and counters. Report goes through `report_reading`, `report_verifying` per grade row, `report_pairing`, `report_computing`, `report_analyzing` and `report_saving`. These events carry no unverified trial text. Report writes nothing before saving.
- Use the saved [report](reports.md) and checks for decisions. The callback stream is transient. A consumer can drop updates without changing the evidence.

---

[CLI reference](cli.md) · [Read a report](reports.md) · [Architecture](arch.md)
