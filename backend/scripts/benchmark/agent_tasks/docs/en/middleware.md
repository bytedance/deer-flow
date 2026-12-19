# Middleware patches

[All guides](../../README.md) · [简体中文](../cn/middleware.md)

Choose `source_patch` for a change to Python behavior in the Harness. A comparison should answer three questions. Did the worker load the intended code? Did the turn reach the path of interest? Did the resulting request satisfy the invariant?

## Try a reviewed patch

Start in `backend/` after [setup](quick-start.md). This example restores the old behavior in A. B runs the current code. Read the [reverse diff](../../experiments/patches/9171-revert.patch) first. The workers execute trusted Python with local privileges.

```sh
WORK=$(mktemp -d)
CASE="$WORK/experiment"
mkdir "$CASE"
mkdir "$CASE/patches" "$CASE/tasks" "$CASE/scripted"
cp -R scripts/benchmark/agent_tasks/tasks/system-stable-tool-result "$CASE/tasks/"
cp scripts/benchmark/agent_tasks/scripted/system-stable-tool-result.yaml "$CASE/scripted/"
cp scripts/benchmark/agent_tasks/experiments/patches/9171-revert.patch "$CASE/patches/reviewed.patch"
cat > "$CASE/experiment.yaml" <<'YAML'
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
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline plan "$CASE"
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline "$CASE" --batch pilot --archive "$WORK/archive"
```

Read `$WORK/archive/index.md`. Expect one valid pair. Only A should fail `system-stable`. The test adapter supplies the model request evidence required by this task.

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

---

[Evidence and observers](evidence.md) · [Read a report](reports.md) · [Troubleshooting and privacy](operations.md)
