# Middleware patches

[All guides](../../README.md) · [简体中文](../cn/middleware.md)

Choose `source_patch` for a change to Python behavior in the Harness. A comparison should answer three questions. Did the worker load the intended code? Did the turn reach the path of interest? Did the resulting request satisfy the invariant?

## Try a reviewed patch

Start in `backend/` after [setup](quick-start.md). This example restores the old behavior in A. B runs the current code. Read the [reverse diff](../../experiments/patches/9171-revert.patch) first. The workers execute trusted Python with local privileges.

```sh
CASE=$(mktemp -d)
mkdir "$CASE/patches"
cp scripts/benchmark/agent_tasks/experiments/patches/9171-revert.patch "$CASE/patches/reviewed.patch"
cat > "$CASE/prompt.yaml" <<'YAML'
name: prompt-replay
model:
  name: scripted
  display_name: Scripted
  model: scripted
  use: scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel
tasks: [system-stable-tool-result]
trials: 1
subject:
  harness: {revision: HEAD}
intervention:
  type: source_patch
  control: {patch: patches/reviewed.patch}
  treatment: {patch: null}
YAML
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline plan "$CASE/prompt.yaml"
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline "$CASE/prompt.yaml" --batch pilot --archive "$CASE/archive"
```

Read `$CASE/archive/index.md`. Expect one valid pair. Only A should fail `system-stable`. The test adapter supplies the model request evidence required by this task.

### Substitute your own change

1. Use a clean Harness at the chosen base. `HEAD` resolves to the full local commit ID at load time. An explicit full commit ID also works. The checked-out Harness must match that tree even in a shallow clone.
2. Prepare a standard repository-relative Git diff against the base. For example, with `CANDIDATE` set to a local commit, run `git -C .. diff HEAD "$CANDIDATE" -- backend/packages/harness/deerflow/` from `backend/` and save the reviewed output under `$CASE/patches/`. Inspect every hunk. Only edits to existing Python modules in this subtree are supported. Exclude additions, deletions, moves, mode changes, binary files and links.
3. For a forward change set `control: {patch: null}` and point `treatment.patch` at the new relative file under the YAML directory. Both arms may carry a shared adjustment. Their resulting code must differ. Keep Gateway, extension API, dependencies, evaluator, settings and task materials fixed. Use [a task](tasks.md) that reaches the changed branch.
4. Preview again and inspect the module diff. Run a fresh plan after any edit. Never treat successful import as a behavioral check.

[Source preparation](../../core/materials/harness.py) applies patches to separate staged trees. Plan freezes tree, patch and host code digests and the preview imports. A source comparison can have identical assembly descriptors. Each trial must match its own preview. `settings_sha256` covers the written configuration and run context before secret expansion. Only the pinned SQLite and Skill paths are normalized. Both previews must agree.

Inspect the sealed `subject.json` for origins, loaded file digests and unloaded target modules. The parent and the offline grader check receipts against the plan. Digests detect drift within a trusted run. They cannot isolate hostile code.

## Verify prompt stability across a tool call

Run both scenarios in [system-prompt-stability](../../experiments/system-prompt-stability.yaml) for [#9171](https://github.com/bytedance/deer-flow/pull/9171). The reverse patch undoes the relevant changes in `71d6e30ca`.

```sh
PROMPT=$(mktemp -d)
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline system-prompt-stability --batch smoke --archive "$PROMPT"
```

- `system-stable-tool-result` reads a note, gets a successful tool result and retries a subsequent model call. `system-stable-first-durable` creates the first durable field for the thread.
- Match the tool name and invocation ID in state to its successful result, then to the ordered call and receipt in the follow-up request. A different tool's successful receipt cannot satisfy this check. Require a nonempty system digest and one occurrence of every expected protocol marker before comparing digests.
- Expect **two valid pairs**, A passing 0/2 and B passing 2/2. The only A failures should be `system-stable`. This tests tool-bound requests. Components cover calls without tools. A provider's handling of thinking signatures remains untested.

## Measure the exact budget boundary

For [#9191](https://github.com/bytedance/deer-flow/pull/9191), A restores the old `>=` refusal. B retains the `>` check. Both patches pin the prompt date to 2026-12-19. Start with [calibration](../../experiments/context-budget-calibration.yaml).

```sh
BUDGET=$(mktemp -d)
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline context-budget-calibration --batch smoke --archive "$BUDGET"
```

Inspect the calibration check's `fields` in both rows of `grades/<grade-id>/grades.jsonl`. The first lead request in turn two must contain both turns. Both rows must agree with the [saved calibration](../../tasks/budget-exact/hidden/calibration.json). Withhold the boundary conclusion if they differ.

Subtract the output reserve (1,024), system prompt (2,247) and tool schemas (5,289) from the model window. The protected message needs 27 tokens. History accounts for 760. At exactly 27, the fixed guard can keep the active message alone. Run [the three levels](../../experiments/context-budget-boundary.yaml) using the same shell.

```sh
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline context-budget-boundary --batch smoke --archive "$BUDGET"
```

| Window | Available | A history tokens | B history tokens |
| ---: | ---: | ---: | ---: |
| 8,586 | 26 | 760 | 760 |
| 8,587 | 27 | 760 | 0 |
| 8,588 | 28 | 0 | 0 |

Read `scenario`, `current-kept`, `history` and `state-intact`. Check the system and active digests, the retained history against the calibrated messages, and both turns in the stored thread. Expect **three valid pairs**. Only A at `budget-exact` should fail `history`. A missed precondition gives `eval_error` with `scenario_missed` and excludes the pair. A failure at a verified boundary counts.

### Recalibrate after an intentional change

Keep the previous archive. Review the changed input, repeat calibration and copy the agreed fields plus the control execution ID, seal and grader digest into each `budget-{below,exact,above}/hidden/calibration.json`. Set `window` and each task's `context_window` to reserve + system + tools + protected, offset by −1, 0 or +1. Update the example requests, run `validate-tasks` and repeat all three levels. These numbers describe the scripted requests and cannot establish provider billing.

---

[Evidence and observers](evidence.md) · [Read a report](reports.md) · [Troubleshooting and privacy](operations.md)
