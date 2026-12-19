# Task authoring

[All guides](../../README.md) · [简体中文](../cn/tasks.md)

A task defines the same question for both arms. Keep the behavior to judge
separate from the change you are testing. Start with the smallest observable
outcome and a counterexample that proves your check can fail.

## Run a standalone experiment

After [setup](quick-start.md), run the block from `backend/`. It creates all five
files outside the checkout and keeps results in a separate private archive.
The same directory can travel with the PR. Review the entire input first.
Validation can execute `probe.py` on the host. The runner also executes trusted
source patches, Skill code and any selected tools.

```sh
ROOT=$(mktemp -d)
CASE="$ROOT/receipt"
TASK="$CASE/tasks/receipt-demo"
mkdir -p "$TASK/reference/outputs" "$TASK/negative/missing" "$CASE/scripted"
sed 's/deliver-csv-summary/receipt-demo/g' scripts/benchmark/agent_tasks/experiments/smoke.yaml > "$CASE/experiment.yaml"
cat > "$TASK/task.yaml" <<'YAML'
type: artifact_delivery
tier: regression
description: Synthetic test of JSON file delivery.
turns:
  - Write a JSON file at /mnt/user-data/outputs/receipt.json and present the file.
checks:
  - {id: delivered, kind: delivered, path: outputs/receipt.json}
  - {id: parses, kind: json_file, path: outputs/receipt.json}
YAML
printf '%s\n' '{"ok":true}' > "$TASK/reference/outputs/receipt.json"
printf '%s\n' '{"fails":["delivered","parses"],"delivered":[]}' > "$TASK/negative/missing/expect.json"
cat > "$CASE/scripted/receipt-demo.yaml" <<'YAML'
turns:
  - - tool_calls:
        - name: write_file
          args:
            description: Write a synthetic receipt
            path: /mnt/user-data/outputs/receipt.json
            content: '{"ok":true}'
    - tool_calls:
        - name: present_files
          args: {filepaths: [/mnt/user-data/outputs/receipt.json]}
    - text: The receipt is ready.
YAML
export PYTHONPATH=.
uv run --offline python -m scripts.benchmark.agent_tasks validate-tasks --experiment "$CASE"
uv run --offline python -m scripts.benchmark.agent_tasks plan "$CASE"
uv run --offline python -m scripts.benchmark.agent_tasks pipeline "$CASE" --batch smoke --archive "$ROOT/archive"
printf '%s\n' "$ROOT/archive/index.md"
```

Expect `receipt-demo: ok` and **one eligible pair**. Both arms should deliver
parseable JSON. The checks permit any JSON value. To test delivery separately,
put valid JSON at `negative/unpresented/outputs/receipt.json` in the task and
write `{"fails":["delivered"],"delivered":[]}` to its neighboring `expect.json`.

## How inputs are resolved

| Argument | Task and script sources |
| --- | --- |
| `smoke` or a standalone YAML file | The installed [tasks](../../tasks/) and [scripts](../../scripted/) |
| `"$CASE"`, a directory | `$CASE/experiment.yaml` selects `$CASE/tasks/<id>/task.yaml`. Scripted trials read `$CASE/scripted/<id>.yaml` |

Pass the **directory itself** for local inputs. Passing the YAML file directly
selects the installed catalog even if it sits inside a directory. Use `./name`
if the directory shares a built-in experiment name. Give the definition a
stable `name` or it defaults to `experiment`. `tasks: ["*"]` selects local IDs
in sorted order. An empty selection, a missing selected task or a missing
required script stops planning. The runner never fills gaps from the other
catalog. Use regular files and directories under the root. Source patch paths
are relative to the manifest. Environment profiles and approved observers
remain under runner control.

Use that same directory with `run --out` or [`run --from-plan`](archive.md).
A frozen run checks the current definition, tasks, rubrics, scripts and
patches before starting. After a run, Grade and Report use the staged copy
and recorded evidence. Use `grade --tasks "$CASE/tasks"` only for an explicit
grader override. The [Python API](python.md) offers `spec.load_tasks()`.

## Make the checks meaningful

| Need | Check or file |
| --- | --- |
| Listed by the Gateway as presented | `kind: delivered` with `path` |
| Stored file or parseable JSON | `file_exists` or `json_file` with `path` |
| Event count | `event` with `type` and optional `min_count` |
| Exact business rules or request facts | `python` with `fn: "probe:check_name"` in the task's `probe.py` |
| Scenario required for a valid measurement | `precondition: true` on that check. Failure excludes the pair with `scenario_missed` |
| Facts visible in reports | `report_fields` selects reviewed numeric or boolean paths from the check's `fields` |

Read the [CSV task](../../tasks/deliver-csv-summary/task.yaml) and
[probe](../../tasks/deliver-csv-summary/probe.py) together. Keep reference
values in `hidden/`. A probe accepts `ProbeContext` and can return a mapping
with `passed`, `fields` and `detail`. Treat malformed output as a failed check.
An exception can turn the trial into an evaluation error and remove a real
failure. Compare exact decimal values where the inputs are exact. Reject
duplicate keys, non-finite values, wrong columns, padded IDs and unexpected
fields if the task contract excludes them.

- Every check must pass `reference/` and each `positive/<case>/`. Include
  alternate correct representations. For every `negative/<case>/` the
  actual failed IDs must exactly equal `expect.json`'s nonempty `fails`.
  Cover each check with at least one negative case. Add missing, malformed
  and wrong-value examples before shipping this demo as a real task.
- Task `requires` describes [environment capabilities](environments.md).
  Check `requires` declares [evidence](evidence.md). Observed scenarios
  can use a full `evidence.json` or a [patch against the reference](evidence.md).
- IDs use lowercase letters, digits and hyphens, starting with a letter or
  digit. Use IDs in the experiment. Validate the suite again after a change.

## Deliver inputs over several turns

Files in `seed/uploads/` arrive before the first turn. Use nonhidden regular
files directly inside it. Put later inputs directly under `materials/`
with unique names across all uploads. A `turns` fragment can mix forms.

```yaml
turns:
  - text: Draft a note from the first source.
    uploads: [first.txt]
    snapshots: [uploads/first.txt, outputs/note.txt]
  - Review the draft.
  - text: Integrate the update and present the note.
    uploads: [update.txt]
    snapshots: [outputs/note.txt]
```

The worker checks the actual upload bytes before each run and waits for the
previous terminal event. An abnormal stop ends the sequence. Snapshot paths
must stay under `uploads/`, `workspace/` or `outputs/`. Absolute paths, links,
hidden parts and traversal are refused.

Open `turns.json` for run IDs, visible files, snapshot digests and `missing`.
Captured files live in `snapshots/<turn>/`, starting at 1. A missing draft
at capture is evidence. Losing a captured file later breaks verification.
Final delivery is checked against final user data and the delivery event.

```sh
uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'turn_materials or turn_schedule'
```

These two- and six-turn tests leave `editing-diagnostics.json` in the test
temporary directory. Inspect blind overwrite blocking, actual read-back,
retry arguments and duplicate final lines independently. Scripted recovery
cannot predict how frequently a model will recover.

---

[Scripted models](scripts.md) · [Evidence and observers](evidence.md) · [Grading rules](grading.md)
