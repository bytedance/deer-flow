# Troubleshooting and privacy

[All guides](../../README.md) · [简体中文](../cn/operations.md)

Keep the original archive private. Start with the failed stage, its event and the affected task, arm and repetition. Recreate failures in a fresh output directory so that the original evidence remains available.

## Before spending another run

From `backend/`, check the checkout, tools and a native preview. For the failing design substitute its name or YAML path and use the [approved adapter](evidence.md) if it requires test observations. Ordinary Plan without `--out` gives diagnostics without creating an output directory.

```sh
git rev-parse HEAD
git status --short
uv --version
uv run --offline python --version
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks plan smoke
```

| Symptom | What to do |
| --- | --- |
| Archive event contains only an exception class | Preview separately. Look for a YAML line or validation path and error type. Unrecognized keys are masked as `*`. Only declared list indices appear as positions |
| `no_provider` or `scope_not_covered` | Check the evidence ID, major version, caller scope and entry point. A missing optional source leaves a reason |
| Identical assemblies | Compare effective values and paths. A declared config change must affect assembly. A source patch follows a different [policy](arch.md) |
| `missing capability` | Compare task `sandbox` and `requires` with the shared profile before Docker preflight |
| `environment preflight failed` | Check the local daemon, pinned images and [profile probes](environments.md) |
| `environment probe cleanup unconfirmed` | A preflight container may remain even though no trial started. Verify ownership before proceeding |
| `environment cleanup unconfirmed` | Inspect the affected trial's attempt, intent and instance records. Match daemon, labels and complete IDs before removing resources |
| All stages finished but no valid pair | Inspect `unexpected_rows`, `paired.excluded_pairs`, task and arm flags, scenario preconditions and seals. Follow [grading](grading.md) |
| `seal_broken` or `stale_grade` | Compare original plan, trial, seal and grade references. Restore a trusted copy or execute again. Preserve the damaged copy for diagnosis |

### macOS creates an unexpected temporary file

If the host-isolation test finds only `xcrun_db` in its otherwise empty temporary directory, check which Git launcher ran. Apple's `/usr/bin/git` can create that cache during a revision lookup. In the test shell use the installed developer tools directly and repeat the same test. Keep the assertion intact.

```sh
export PATH="$(dirname "$(xcrun --find git)"):$PATH"
uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k scripted_experiment_runs
```

## Why a frozen run is refused

A refusal may include a `drift` list in the Run event. [The archive reader](../../core/archive.py) compares definition bytes and code **before parsing**. An edited definition can therefore be reported as drift even when it no longer parses. Unreadable selected tasks, the environment, schedule and task digests are checked before executing the affected material.

| Entry in `drift` | Inspect first |
| --- | --- |
| `definition` or `definition or selection` | Original experiment definition and selected tasks |
| `code.host.gateway`, `code.host.extension_api` | Gateway or extension API tree |
| `code.host.runner` | Runner code roots, top-level Python files, or a legacy plan lacking separate host parts |
| `code.harness`, `code.dependencies` | Harness sources, interpreter, installed package versions and dependency locks |
| `environment` | Selected profile, images and capabilities |
| `script`, `observer` | Script files, observer implementation and bindings |
| `turn schedule`, `task or evaluator` | Turn and upload schedule, task, rubric or staged copy |
| `source` | Original patch, revision and arm-specific material snapshots |

[Runner identity](../../core/materials/harness.py) covers top-level Python files and **every non-bytecode file** below `cli/`, `core/` and `runtime/`. This includes nested `AGENTS.md` and stray editor files such as `.DS_Store`. An undeclared top-level package is treated as code. The top-level README, top-level guidance and `docs/` are outside this digest. Selected tasks, experiments, scripts and profiles have separate bindings.

**After updating the checkout**, create a new design if a code-root guide changed. A pending design from before those files were added will be refused. Use its original checkout and environment if the exact design must still run. Completed evidence can still be [regraded](archive.md) subject to the normal checks. Keep older evidence unchanged.

## Protect credentials and outputs

- Use trusted experiments, probes, patches, observers and model classes. Workers import Python with local privileges. A digest can reveal drift but cannot make arbitrary code safe.
- Use whole-value environment references such as `$OPENAI_API_KEY`. [Configuration checks](../../core/config.py) reject literals under credential keys, including numbers and booleans, literal header values, inline bearer values and URLs with user information. Put the **entire** header or URL in the variable. Token counts such as `max_tokens` can be numeric. Reserve `AGENT_TASKS_*` for runner controls.
- Referenced values shorter than eight characters risk rewriting unrelated text and are refused. Referenced values in staged tasks, scripts or selected Skill materials also stop Plan. Keep secrets out of those materials entirely.
- Each worker gets an allowlist including path, locale and proxy variables plus the references it needs. It has a private home and temporary directory. Keep tracing keys, deployment settings and unrelated credentials out of the job.
- The runner substitutes references in text and JSON-escaped text before keeping outputs and computing fingerprints. It also handles proxy credentials and referenced URL user information. A non-text file containing a matched secret can be removed and named in `gateway.log`. Check `redacted_files`. Rewriting delivered user data invalidates evaluation. Other encodings, including base64, can escape redaction.
- Ordinary `plan --out` and `run --out` claim a new or empty directory with `.agent-tasks-owner`. Relative paths start at the invoking directory. Use a private temporary path outside Git. Output can contain prompts, model replies, uploaded data, logs and local paths even after filtering.

## Know the execution limits

- Only opt into `--live` when the effective model on every task, provider budget and secrets are reviewed. A mixed plan can incur charges. Batch names, offline dependency resolution and the model-call switch do not disable network access by tools. The token threshold is checked after execution. There is no spending cap.
- The default profile offers file tools. The runner controls extensions, MCP, storage and the tool set. It refuses `interaction: autonomous` and human tool approval. Subagent accounting does not establish successful delegation. A prompt can also change at midnight. [The budget patches](middleware.md) pin the date.
- With Python's default interrupt handler, Ctrl-C ends the active process group on POSIX and only the trial process on Windows. An already finished worker keeps its result. An interrupted worker can leave an `Interrupted` Harness record. The parent finishes redaction and sealing before exit 130, including on repeated interrupts. Later trials may have no record. Follow [partial recovery](archive.md).
- After changes to model errors or thread data, run `make test-benchmark`. An assembly descriptor change can break Plan. A changed thread identity can surface as `state_unverified`. A missing fallback marker can silently turn a provider failure into a failed attempt. Pending-retry detection also uses a Gateway warning whose text can change.

---

[Archives and regrading](archive.md) · [Grading rules](grading.md) · [Environments](environments.md)
