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
and measures nothing. An experiment in which any trial would call a provider
needs `run --live`.

Credentials are environment references such as `$OPENAI_API_KEY`, because the
config and the run context of every trial are written to the output directory.
`plan` refuses a literal string under a key that names a credential (also in a
list), a `Bearer ...` value and a URL with user info, in the model block, every
config patch and every run context. DeerFlow resolves a `$NAME` only when it is
the whole value, so the variable holds the whole header or the whole URL.

A trial process does not inherit the shell environment. It gets the variables
listed in `config.INHERITED_ENV` (path, locale, temporary directory, proxy) and
the `$NAME` references of its own config, so tracing keys, deployment switches
and a developer's DeerFlow settings cannot change a trial.

`plan --out` and `run --out` refuse a directory that exists and is not empty,
so the files of two experiments never mix. Keep the output out of Git: it holds
prompts, model output and the files the agent wrote.

Ctrl-C during `run` ends the running trial's whole process group, records that
trial as a harness error and stops; the command exits with 130. The trials that
never started have no record, and the report lists their pairs as planned and
not run.

## Stages

| Stage | What it does | Calls a model |
| --- | --- | --- |
| `validate-tasks` | Runs each task's checks over its `reference/` tree, which must pass, and its `negative/` trees, which must fail the checks they name; every check must be named by at least one negative tree | no |
| `plan` | Assembles both arms as a run would, records what each arm built, and refuses when the arms differ outside the declared lever or assemble to the same agent | no |
| `run` | Plans, then runs the trials one at a time, each in its own process with its own home, config and database; checks that each trial ran the agent `plan` assembled; collects the evidence | yes |
| `grade` | Triage, checks and metrics for every trial, from the evidence alone | no |
| `report` | Pairs the arms by task and repetition and compares them | no |

`run` and `grade` share only the files in the output directory (`bundle.py`
describes them), so a finished run can be graded again after a check changes.
`plan` records two digests per task. One covers what the agent was given: the
turns, the scenario and the seed files. When it differs at grading time the
evidence answers another question, and the task's trials become `eval_error`.
The other covers the checks, `probe.py` and `hidden/`. When it differs the
trials are graded with the current checks, each grade carries the flag
`grader_changed`, and the report names the task in a caveat.

The two arms of a pair run back to back, and the arm that goes first alternates
between repetitions, so provider drift over time does not line up with one arm.

## Reading a report

A check looks at the final state: the files in the thread's user data and the
delivery the run recorded. How the agent got there (turns, tool errors, tokens,
cache reads, wall time) is reported per arm and never decides a pass.

Token and call totals come from the Gateway's run records, so they include
subagents and middleware, whose calls are not in the lead agent's event stream.
The cache hit ratio is the lead agent's own: cache reads over the lead agent's
input tokens.

Before a trial is scored it is triaged:

| Triage | Meaning | In the pass rate |
| --- | --- | --- |
| `behavior` | The agent had a fair attempt | yes |
| `budget` | The run was stopped at the wall budget or on a turn, token or loop limit, or it used more than `budget.max_tokens` | yes |
| `blocked` | The provider or the harness prevented a fair attempt: a provider failure, a harness error, an interrupted or killed trial process, an interrupted model stream, or evidence that is incomplete | no |
| `eval_error` | A check failed to run, the task no longer loads, or what the agent was given changed after the run | no |

A `budget` trial is graded by its checks like any other, on the state it left
behind. A trial with several turns stops after a turn that hit a limit or was
interrupted, and that turn decides its class.

A failed model call is `blocked` when DeerFlow's own model error handling
classified it as a provider failure: authentication, quota, rate limit, a
transient or transport error, an empty response, admission, or an open circuit
breaker. That classification is the marker on the last message of the thread
state, which the trial collects. A context overflow and an unclassified error
stay failed attempts. A failure that a retry recovered excludes nothing. When
the state of a failed run was not collected, the events decide only for a known
provider or transport error; otherwise the trial is `blocked` as incomplete
evidence, because the failure cannot be attributed.

A pair is excluded when either side is `blocked`, `eval_error` or missing, or
when both arms ran the same assembled agent. Every number that compares the arms
(pass rates, mean cost per trial, the per-task counts and labels) is computed
over the included pairs only, so both arms are measured on the same tasks and
repetitions. The trial inventory at the top counts all trials and compares
nothing. The report takes the planned pairs from `experiment.json`: a pair with
no trial on either arm is an excluded pair and is named in a caveat, so a run
that stopped early does not read as a complete one.

Each task carries labels: `no-lift`, `negative-delta`, `control-saturated`
(control passed every repetition, so the task cannot show an improvement),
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
cannot fail on a guess, and make a probe as strict as the prompt and no
stricter. Give every task at least a wrong value, a malformed file and a
missing file among its negative cases, name every check in at least one of
them, and run `validate-tasks`. Label synthetic data as synthetic. To run a task
with the scripted model, add `scripted/<id>.yaml`. A script step can also fail
the way a provider does; `scripted_model.py` lists the forms.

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
- No committed task has more than one turn, a subagent or a skill. A two-turn
  run is covered by a test on a real Gateway. The scripted model plays the lead
  agent only, so subagent and middleware usage is covered with synthetic run
  records.
- A live run has not been exercised. The provider-failure triage is tested on
  failures the scripted model raises through the real Gateway, not on a real
  provider's errors.
- `--live` gates model calls. A tool or MCP server that reaches the network is
  not gated.
- A killed or interrupted trial takes its whole process group with it on POSIX.
  On Windows only the trial process is killed.
- Two readings depend on DeerFlow internals and not on a public contract: the
  assembly descriptor, which the trial captures while the agent is built, and
  the fallback marker on the last message of the thread state, which says why a
  model call failed. A change to the first fails loudly in `plan`. A change to
  the second is silent: a provider failure then carries no marker and most such
  trials are graded as failed attempts. The tests that fail a model call on a
  real Gateway assert the marker, so run `make test-benchmark` after a change to
  the model error handling.
