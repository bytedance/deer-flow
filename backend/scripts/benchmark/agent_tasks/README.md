# Agent task evals

This benchmark runs the lead agent end to end on small tasks and checks what it
delivered. Its purpose is a controlled comparison: the same tasks run under two
configurations that differ in one harness lever, and the report shows whether
the pass rate and the token cost changed.

Every trial goes through the real Gateway app, so the run journal, the run event
store and the full middleware chain take part. Only the model can be replaced:
the scripted model makes the whole pipeline run offline for tests.

## Concepts

- A **task** is the exam question: a prompt, seed files, the checks that grade
  the result, and the scenario it needs. It does not know which variants will be
  compared. Tasks live in `tasks/<id>/`.
- An **experiment** is one comparison: the lever it declares, a config patch for
  the `control` arm and one for the `treatment` arm, the tasks, the repetitions
  and the model. Experiments live in `experiments/<name>.yaml`.
- A **trial** is one `(task, arm, repetition)`.

## Run

From `backend/`:

```bash
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks validate-tasks
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks plan smoke
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks run smoke --out /tmp/agent-tasks-smoke
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks grade /tmp/agent-tasks-smoke
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks report /tmp/agent-tasks-smoke
make test-benchmark
```

`smoke` uses the scripted model and calls no provider. It checks the pipeline
and measures nothing. An experiment whose model block calls a provider needs
`run --live`; its credentials are environment references such as
`$OPENAI_API_KEY`, and `plan` refuses a literal secret.

The output directory must be new. Keep it out of Git: it holds prompts, model
output and the files the agent wrote.

## Stages

| Stage | What it does | Calls a model |
| --- | --- | --- |
| `validate-tasks` | Runs each task's checks over its `reference/` tree, which must pass, and its `negative/` trees, which must fail the checks they name | no |
| `plan` | Assembles both arms as a run would, records what each arm built, and refuses when the arms differ outside the declared lever or assemble to the same agent | no |
| `run` | Plans, then runs the trials one at a time, each in its own process with its own home, config and database; collects the evidence | yes |
| `grade` | Triage, checks and metrics for every trial, from the evidence alone | no |
| `report` | Pairs the arms by task and repetition and compares them | no |

`run` and `grade` share only the files in the output directory (`bundle.py`
describes them), so a finished run can be graded again after a check changes.

The two arms of a pair run back to back, and the arm that goes first alternates
between repetitions, so provider drift over time does not line up with one arm.

## Reading a report

A check looks at the final state: the files in the thread's user data and the
delivery the run recorded. How the agent got there (turns, tool errors, tokens,
cache reads, wall time) is reported per arm and never decides a pass.

Before a trial is scored it is triaged:

| Triage | Meaning | In the pass rate |
| --- | --- | --- |
| `behavior` | The agent had a fair attempt | yes |
| `budget` | A wall, token or loop limit ended the trial | yes |
| `blocked` | The provider or the harness prevented a fair attempt | no |
| `eval_error` | A check failed to run | no |

A pair is excluded when either side is `blocked`, `eval_error` or missing. Each
task carries labels: `no-lift`, `negative-delta`, `control-saturated` (control
passed every repetition, so the task cannot show an improvement),
`treatment-saturated` and `flaky`.

Fewer than three repetitions, or a difference under three percentage points, is
not evidence of a difference. The report says so and computes no significance
test.

## Add a task

```
tasks/<id>/
  task.yaml          prompt, checks, budget (see spec.py)
  seed/uploads/      files uploaded to the thread before the first turn
  hidden/            expected values; a trial never sees this directory
  probe.py           functions for `python` checks
  reference/         a user-data tree every check accepts
  negative/<case>/   a tree with an expect.json naming the checks that reject it
```

State the output path and shape exactly in the prompt, so a correct agent
cannot fail on a guess. Give every task at least a wrong value, a malformed file
and a missing file among its negative cases, and run `validate-tasks`. Label
synthetic data as synthetic. To run a task with the scripted model, add
`scripted/<id>.yaml`.

## Add an experiment

Name the lever, patch it in both arms and nowhere else. `plan` shows the
resulting difference between the assembled agents in `descriptor_diff`; read it
before a paid run. The baseline config keeps the product defaults except for the
pins in `config.py`.

## Limits of this version

- The sandbox is the local one, so tasks have file tools and no shell. Tasks
  with `sandbox: docker` or `interaction: autonomous` are refused.
- `budget.max_tokens` is checked after the trial, not enforced during it, and
  there is no spend cap. Watch a live run.
- The three tasks are artifact deliveries with synthetic inputs. A capable model
  is likely to pass them in both arms, which the report labels as saturated.
  They exercise the pipeline; they are not yet a measure of the agent.
- A live run has not been exercised.
