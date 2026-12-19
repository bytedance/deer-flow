# Public Skills

[All guides](../../README.md) · [简体中文](../cn/skills.md)

Use `skill_content` to isolate the wording of one public Skill. Keep its metadata, scripts, examples and every other supporting file fixed. A task can then check whether the Skill was available, activated, read and followed. These are four different claims.

## Reproduce the data dictionary case

Start in `backend/` after [setup](quick-start.md). The [guidance experiment](../../experiments/data-dictionary-guidance.yaml) uses the commits immediately before and after [#9194](https://github.com/bytedance/deer-flow/pull/9194). Verify both objects locally.

```sh
git cat-file -e '56c5587d97642e2adecab7acf131454703cdf5c1^{commit}'
git cat-file -e '460ff9870b84d72bc22dcb0e7c239617b27a6444^{commit}'
```

If a shallow checkout lacks an object, obtain the corresponding history from a trusted upstream during setup. Plan reads blobs from local Git without fetching, switching branches or substituting working-tree files. The same prerequisite applies to the [Docker SQL examples](environments.md).

```sh
ARCHIVE=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline data-dictionary-guidance --batch smoke --archive "$ARCHIVE"
```

Open `$ARCHIVE/index.md`. Expect **two valid pairs**, with both arms passing twice. The [task](../../tasks/revenue-definition/task.yaml) explicitly invokes `/data-analysis`. The [script](../../scripted/revenue-definition.yaml) uses the same synthetic orders and business dictionary in both arms.

| Question | Where to look |
| --- | --- |
| Was the intended version exposed? | Inspect the revision and file hashes in `experiment.json`, plus the Skill catalog in each assembly |
| Did the agent activate it? | Match `middleware:skill_activation` in `events.jsonl` to the name, category and activation digest |
| Did the relevant read succeed? | Match the dictionary read by path and tool call ID to a successful result **before** the first SQL write |
| Did the artifacts meet the task? | Find delivery of `revenue.json` and `answer.sql`. Check net amounts of 192 and 144 yuan, total 336, and the required query template |

The last row describes the [rubric](../../tasks/revenue-definition/probe.py). Inspect activation and ordering separately for smoke acceptance. The file-only run grants no shell access and executes no SQL. The script fixes the decisions. A passing run establishes that the workflow and checks work under the script. A study of model choices needs live trials.

## Change the pair of revisions

Replace the intervention in the example with one like this. Keep the shared model, tasks and trial count. Omit `subject`, `declared_lever` and per-arm configuration overrides.

```yaml
intervention:
  type: skill_content
  skill: data-analysis
  target: SKILL.md
  control:
    revision: 56c5587d97642e2adecab7acf131454703cdf5c1
  treatment:
    revision: 460ff9870b84d72bc22dcb0e7c239617b27a6444
```

1. Review both full commits. The only difference **inside** `skills/public/<skill>/` must be the body of `SKILL.md`. Front matter and every other file, including scripts, must match. A link, missing file, second changed path or identical body invalidates the design.
2. Plan freezes the entire directory in `staged/materials/<arm>/skills/public/<skill>/`. It records each file's SHA-256, the revision and activation text digest. It scans both trees for referenced secret values before either preview.
3. Preview and Run install verified copies into separate empty Skill directories. Each preview should expose exactly the selected Skill. Only `effective_policies.skill_catalog_hash` may change in the descriptors. Run compares the actual fingerprint against its own preview.
4. Grade checks the frozen bytes and any recorded activation. A mismatch excludes the trial. Add a separate check if your hypothesis requires activation or a particular read order. Merely making a Skill available cannot demonstrate use.

For actual SQL execution, choose the Docker task **and** its shared profile in [environments](environments.md). Keep machine limits fixed within the experiment.

---

[Environments](environments.md) · [Evidence and observers](evidence.md) · [Grading rules](grading.md)
