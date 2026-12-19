# Grading rules

[All guides](../../README.md) · [简体中文](../cn/grading.md)

A trial has two separate decisions. Could the agent be evaluated fairly? If so, did the checks pass? A pair contributes to the comparison only when both sides are eligible and comparable.

## Follow one trial

Open the version's `grades.jsonl` from [the report](reports.md). Identify the task, arm, repetition and execution. Read `triage`, the reason and flags before `passed`. Then inspect the checks and private trial files.

| Triage | Typical cause | Eligible for pass rate |
| --- | --- | --- |
| `behavior` | Ordinary attempt with sufficient evidence | Yes |
| `budget` | Time, turn, token or loop limit reached | Yes, apply checks to the remaining state |
| `blocked` | Provider or infrastructure prevented a fair attempt, or essential run receipts are incomplete | No |
| `eval_error` | Broken seal, wrong identity, wrong assembly, failed probe, invalid observation or scenario missed | No |

A nonzero worker exit beside a usable record can be graded with `nonzero_exit`. A killed or interrupted worker, interrupted model stream or infrastructure failure preventing evaluation is blocked. A fault in the scripted model is an evaluation error. Redaction that rewrites a delivered file also invalidates evaluation.

### A file is missing

For every run in a completed or wall-limited trial, look for exactly one record in `runs.json`, one `run.terminal` with matching final status and one `run.delivery` in `events.jsonl`. Check thread ID, declared run IDs and the copied user-data manifest.

- A single delivery receipt with an empty list establishes that nothing was delivered. A required `delivered` check fails normally, even when the file exists.
- A missing or duplicate receipt blocks the trial, even if one copy lists the right file. One cannot establish a reliable outcome.
- A mismatched trial identity or invalid seal is an evaluation error. Inspect the original archive before rerunning anything.

### A check fails

A normal false result counts as a failed check. A false `precondition: true` marks `scenario_missed` and excludes the pair. A probe exception is a check error. Distinguish malformed agent output (a normal failure when the rubric disallows it) from evidence the evaluator cannot read. See [task authoring](tasks.md).

## Set a common budget

```yaml
budget:
  wall_seconds: 300
  max_steps: 1000
  max_tokens: 150000
```

An experiment budget replaces the task budget. The [specification](../../core/spec.py) defaults to 600 seconds, 1,000 graph steps and no token threshold when no budget is set.

- The wall budget covers the trial across turns. A turn that hits a limit or is interrupted stops later turns. A status response reporting completion can arrive after the deadline and still count as a finish. The client cannot distinguish a slow response from a late finish.
- `max_steps` becomes the Gateway's `recursion_limit` for **each run**. The maximum is 1,000 graph nodes. One model call with middleware can visit many nodes.
- `max_tokens` is checked **after execution**. A known total or confirmed lower bound above the threshold counts as over budget. Incomplete usage below it cannot prove an overrun. Watch live runs separately because there is no spending cap.

Budget-limited trials still need their planned assembly and observation identities. A pending provider retry at the wall deadline is blocked.

## Interpret model and interaction errors

| Evidence | Interpretation |
| --- | --- |
| Failure recovered by retry | Continue grading the resulting attempt |
| Classified auth, quota, rate limit, transport, transient, admission, empty response or circuit breaker error | `blocked` with provider flags |
| HTTP 402 or 404 | Account or model unavailable, `blocked` |
| Context overflow or unclassified rejection such as 400, 413 or 422 | Keep the failed attempt. The change itself may produce a rejected request |
| `waiting_for_input` | `blocked`. No person answers the trial. A normal final answer asking a question is graded |
| Failed run with no usable state or other reliable attribution | `blocked` with incomplete evidence. Inspect state and thread flags |

[Triage](../../core/triage.py) uses the Gateway's fallback marker on the last message of the correct thread and structured run and event data. Error wording alone cannot assign blame. For a pending retry it checks the terminal status, final lead action, `run.end` and retry warning. If the warning is unavailable, known provider and transport classes can still be recognized.

For `model_error_unclassified` the report includes a second comparison dropping every affected pair, plus status codes and error types. If the conclusion changes, inspect `gateway.log` and verify the model setup in both arms.

## Reconcile the pair

[Report](../../core/report.py) starts from planned tasks and repetitions. Rows outside the plan, from another execution (`foreign_grade`), with missing or resealed evidence (`stale_grade`), or repeated for one trial (`duplicate_grade`) appear in `unexpected_rows`. A missing trial, missing grade, duplicate, incompatible grader, change while grading or either ineligible arm can exclude the pair.

Apply the frozen comparison policy. Equal assemblies invalidate a configuration comparison. A [source comparison](middleware.md) can legitimately have equal descriptors and different module contents. Read the policy and each trial's preview match together.

Unplanned fixture evidence can be graded for tests. Its report is unverified and counts combinations named by rows. A sealed trial that has lost its plan fails verification. Neither case is sufficient for release acceptance.

---

[Read a report](reports.md) · [Archives and regrading](archive.md) · [Troubleshooting and privacy](operations.md)
