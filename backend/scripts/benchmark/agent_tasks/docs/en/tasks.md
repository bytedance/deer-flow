# Task authoring

[All guides](../../README.md) · [简体中文](../cn/tasks.md)

A task defines the same question for both arms. Keep the behavior to judge
separate from the change you are testing. Start with the smallest observable
outcome and a counterexample that proves your check can fail.

## Build a task with four files

Use a disposable checkout with [dependencies installed](quick-start.md).
The paths below are relative to `backend/scripts/benchmark/agent_tasks/`.
Create parent directories as needed. The CLI finds tasks in this library.
An experiment can live outside the checkout.

**1. `tasks/receipt-demo/task.yaml`**. The folder supplies the task ID.
The agent sees an absolute path. Checks use paths relative to user data.

```yaml
type: artifact_delivery
tier: regression
description: Synthetic test of JSON file delivery.
turns:
  - Write a JSON file at /mnt/user-data/outputs/receipt.json and present the file.
checks:
  - {id: delivered, kind: delivered, path: outputs/receipt.json}
  - {id: parses, kind: json_file, path: outputs/receipt.json}
```

**2. `tasks/receipt-demo/reference/outputs/receipt.json`**. Save `{"ok":true}`
as UTF-8. A reference tree represents a correct final state.

**3. `tasks/receipt-demo/negative/missing/expect.json`**. Leave out the file
and explicitly record an empty list of presented files.

```json
{"fails": ["delivered", "parses"], "delivered": []}
```

**4. `scripted/receipt-demo.yaml`**. The script drives real file tools in
the test Gateway. It is separate from the checks.

```yaml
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
```

Now run from `backend/`. The first command creates a private directory.
Reuse the [smoke configuration](../../experiments/smoke.yaml) with your task.

```sh
CASE=$(mktemp -d)
sed 's/deliver-csv-summary/receipt-demo/g' scripts/benchmark/agent_tasks/experiments/smoke.yaml > "$CASE/receipt.yaml"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks validate-tasks receipt-demo
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline "$CASE/receipt.yaml" --batch smoke --archive "$CASE/archive"
```

Expect both checks to pass on both arms and one eligible pair. The checks
establish delivery and valid JSON. A valid file with the wrong values could
still pass. To isolate a single failure, put valid JSON under
`negative/unpresented/outputs/receipt.json` and set the neighboring
`expect.json` to `{"fails":["delivered"],"delivered":[]}`.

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
  need matching `evidence.json` in the example trees.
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
