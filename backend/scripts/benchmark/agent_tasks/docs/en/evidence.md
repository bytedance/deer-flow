# Evidence and observers

[All guides](../../README.md) · [简体中文](../cn/evidence.md)

Ask for the fact the check needs. An evidence ID names a meaning and major version. A provider supplies that fact. The runner chooses a trusted provider before assembly and freezes the same choice for both arms.

## Select a source

| Evidence | Source and scope | What it establishes |
| --- | --- | --- |
| `artifacts.v1` | Native `user-data/` and `user-data.manifest.json`, lead or subagent | Final files. Use the delivery receipt to establish presentation |
| `run_events.v1` | Native `events.jsonl` and `runs.json`, lead | Recorded journal, terminal status, delivery and run usage |
| `conversation_state.v1` | Native `state.json`, lead, when collected | Stored thread state. A trial can lack usable state |
| `model_requests.v1` | Approved [request fixture](../../../../../tests/support/agent_tasks_observer.py) | Request facts after transformations at the physical model boundary |
| `context_compaction.v1` | Approved [event fixture](../../../../../tests/support/agent_tasks_compaction.py) | Host-reported compactions reconciled with journal and state |

The [contract](../../core/evidence/contract.py) also names `context_budget.v1`, `tool_raw_results.v1` and `tool_visible_results.v1`. The shipped test adapter supplies no such observers. Tool scenarios join invocation IDs and receipts to state.

## Declare the requirement

The [retry check](../../tasks/system-stable-tool-result/task.yaml) requests both model requests and thread state. Task-level `requires` is reserved for environment capabilities.

```yaml
checks:
  - id: retry-observed
    kind: python
    fn: "probe:retry_observed"
    requires: [model_requests.v1, conversation_state.v1]
```

In an experiment, specify additional required or exploratory evidence separately.

```yaml
evidence:
  required: [run_events.v1]
  optional: [model_requests.v1]
```

[Resolution](../../core/evidence/resolve.py) merges and sorts requests by ID. Required wins over optional. Requested scopes are joined. A native provider takes precedence when it covers the need. An implementation providing several selected capabilities is loaded once. A required gap stops planning. Optional gaps retain a reason. Look for `no_provider`, `ambiguous_provider`, `version_incompatible`, `scope_not_covered`, `not_approved` or conflicting requests and providers.

## Run with the approved fixtures

From `backend/` after [setup](quick-start.md), use [the test adapter](../../../../../tests/support/agent_tasks_offline.py) for offline Plan and Run. The preview and execution have separate IDs. Ordinary Grade and Report work without installing observers.

```sh
EXPERIMENT=compaction-observation
NEW_DIR=$(mktemp -d)
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline plan "$EXPERIMENT" --out "$NEW_DIR/preview"
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline run "$EXPERIMENT" --out "$NEW_DIR/run"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$NEW_DIR/run"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$NEW_DIR/run"
```

The ordinary entry point's approval list is empty. The adapter approves the test bindings only for its invocation, fixes protocol markers across arms and rejects live models. The fixtures exercise the real host lifecycle. Production observers belong in reviewed independent extension packages.

## Check placement and identity

- `MODEL_LOGICAL` surrounds one decision. `MODEL_PHYSICAL` sees individual attempts after request transformations. Retries can return to the physical boundary. Neither shows the serialized HTTP body, retries inside the SDK, provider acceptance or hidden intermediate middleware variables.
- [The collector](../../runtime/collector.py) records run, turn, caller, logical call, attempt and placement. The request fixture records ordered roles, content and tool hashes, lengths and approved marker counts. It omits message text. System digests keep content and block order while excluding generated message IDs.
- The default scope is lead. A caller recorded as `subagent:<name>` must be covered by the plan. Collection and offline replay reject a wrong caller or placement. A host event has an `event` identity and observer `registration` in place of a model `call` and placement.
- The trial has `observations/manifest.json` and selected `<evidence-id>.jsonl` members. [Manifest verification](../../core/evidence/manifest.py) checks membership, provider, digests, sequence and trial identity. Missing, added, changed or linked members, or an observer set differing from the plan, invalidate this trial. Unaffected pairs can still be scored.

## Read a verified view

In a Python probe, use `ctx.state` for native state and the declared evidence reader for observed records. This helper returns complete lead attempts for further checks.

```python
def lead_attempts(ctx):
    view = ctx.evidence.get("model_requests.v1")
    records = view.require()
    if not view.complete:
        raise ValueError("incomplete model request evidence")
    return [row for row in records if row.call and row.call.caller == "lead"]
```

The [reader](../../core/evidence/reader.py) rejects access outside the check's declarations. `require()` tests availability. Check completeness separately before counting. A present empty sequence is meaningful only with adequate coverage.

| View | Meaning |
| --- | --- |
| `not_requested` or `state == "not_selected"` | The plan did not request or select it. Inspect the selection reason |
| `unobserved` with a selected provider | Missing evidence. An empty list cannot represent it |
| `available` with `complete == False` | Partial coverage. Some records may be readable. Required checks remain unscored |
| `available` and complete | Use the records. For host events inspect `expected` and `basis` to interpret a confirmed zero |
| Failed verification | No view is returned. Grade treats the trial as an evaluation error |

Missing and partial coverage surface as `unobserved` and `partial_evidence`. Report includes reasons when present. See [compaction](compaction.md) for independent confirmation of zero events.

## Test a probe without a worker

Start with a complete [reference/evidence.json](../../tasks/compaction-single/reference/evidence.json). Map `conversation_state.v1` to an object, `run_events.v1` to the example journal if needed, and each observed ID to an array of observation records in sequence from 1. Use 32 zeroes for `execution_id`, the real task ID, arm `fixture` and repetition 1. Without an explicit example journal the self-check models a clean delivery.

A case under `positive/` or `negative/` can supply its own `evidence.json` or a
nonempty `evidence.patch.json` in JSON Patch format. Choose one. Each patch
starts from the task's reference. For example, [this counterexample](../../tasks/compaction-single/negative/other-kept-count/evidence.patch.json)
changes only the recorded number of retained messages.

```json
[
  {"op": "replace", "path": "/context_compaction.v1/0/facts/kept_message_count", "value": 1}
]
```

The matching [expect.json](../../tasks/compaction-single/negative/other-kept-count/expect.json)
names `sources` as the only failed check. Validation applies the patch in
memory, reads the journal and observations from the result and checks that
exact set. Missing references, invalid operations and changed outcomes fail
validation. Keep a full example when a diff obscures the scenario. Both
forms are validation inputs only. Neither is staged or used to change
recorded trial evidence.

Keep observers read-only. Reuse the [extension placements](../../../../../packages/extension-api/deerflow_extension_api/placement.py) and [contracts](../../../../../packages/extension-api/deerflow_extension_api/contracts.py) when possible. Capture facts that another reader can check. Let offline probes decide scores. Keep provider selection under runner control and previews free of trial records and extra model calls.

---

[Compaction](compaction.md) · [Grading rules](grading.md) · [Regression matrix](regression.md)
