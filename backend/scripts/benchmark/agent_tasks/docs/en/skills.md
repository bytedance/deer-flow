# Public Skills

[All guides](../../README.md) · [简体中文](../cn/skills.md)

Use `skill_content` to isolate the wording of one public Skill. Keep its metadata, scripts, examples and every other supporting file fixed. A task can then check whether the Skill was available, activated, read and followed. These are four different claims.

## Verify the adapter locally

The [contract test](../../../../../tests/test_bench_agent_tasks_run.py) creates two local Git commits for a synthetic Skill. It requests activation on the file-delivery task and verifies the installed content, activation digest and offline grades. It works with a shallow checkout. Run it from `backend/` after [setup](quick-start.md).

```sh
PYTHONPATH=. uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k skill_content
```

## Choose two revisions

Keep a specialized scenario in a [standalone directory](tasks.md). Start with its model, tasks and trial count. Remove `arms`, `declared_lever` and `subject`. Add the following block to `experiment.yaml` and replace both sample IDs with full commit IDs available locally. Set `skill` to your public Skill.

```yaml
intervention:
  type: skill_content
  skill: data-analysis
  target: SKILL.md
  control:
    revision: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  treatment:
    revision: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
```

1. Review both full commits. The only difference **inside** `skills/public/<skill>/` must be the body of `SKILL.md`. Front matter and every other file, including scripts, must match. A link, missing file, second changed path or identical body invalidates the design.
2. Plan freezes the entire directory in `staged/materials/<arm>/skills/public/<skill>/`. It records each file's SHA-256, the revision and activation text digest. It scans both trees for referenced secret values before either preview.
3. Preview and Run install verified copies into separate empty Skill directories. Each preview should expose exactly the selected Skill. Only `effective_policies.skill_catalog_hash` may change in the descriptors. Run compares the actual fingerprint against its own preview.
4. Grade checks the frozen bytes and any recorded activation. A mismatch excludes the trial. Add a separate check if your hypothesis requires activation or a particular read order. Merely making a Skill available cannot demonstrate use.

Run Plan and Pipeline with the directory path. To require activation, check `middleware:skill_activation` in the trial journal and match the Skill name, public category and expected digest. Scripted calls verify the path you prescribed. Claims about independent tool choice need a separate live experiment. Use [a Docker profile](environments.md) if a task needs a shell.

---

[Environments](environments.md) · [Evidence and observers](evidence.md) · [Grading rules](grading.md)
