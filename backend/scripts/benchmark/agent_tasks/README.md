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
`plan` refuses a literal string anywhere below a key that names a credential,
every literal value in a mapping of headers, a `Bearer ...` value and a URL
with user info, in the model block, every config patch and every run context.
The check prefers a wrong refusal to a leaked secret: a refused value that is
not a secret goes into a variable all the same. DeerFlow resolves a `$NAME`
only when it is the whole value, so the variable holds the whole header or the
whole URL.

The Gateway resolves a reference before it builds the agent, so the value
reaches the description of the assembled agent and can reach a log line. The
runner replaces every referenced value by its `$NAME` in each file it leaves
under the output directory, and the assembly fingerprint is computed after that
replacement. A file that is not text and holds a value, such as the trial's
database after a provider error, is deleted and named in `gateway.log`. The
credentials in an inherited proxy variable are replaced the same way. `plan`
refuses a referenced variable whose value is shorter than eight characters,
because replacing it would rewrite unrelated text: write a value that is not a
secret into the config as it is. The replacement finds a value as it is written
and as JSON escapes it. It does not find another encoding, such as base64.

A trial process does not inherit the shell environment. It gets the variables
listed in `config.INHERITED_ENV` (path, locale, proxy) and the `$NAME`
references of its own config, so tracing keys, deployment switches and a
developer's DeerFlow settings cannot change a trial. Its home and its temporary
directory are inside the trial's own directory.

`plan --out` and `run --out` refuse a directory that exists and is not empty,
so the files of two experiments never mix. They claim the directory with the
file `.agent-tasks-owner` at the moment they check it, so two commands started
together cannot share it. A relative path names a place below the directory the
command runs in. Keep the output out of Git: it holds prompts, model output and
the files the agent wrote.

Ctrl-C during `run` ends the running trial's whole process group, records that
trial as a harness error and stops; the command exits with 130. The trials that
never started have no record, and the report lists their pairs as planned and
not run.

## Stages

| Stage | What it does | Calls a model |
| --- | --- | --- |
| `validate-tasks` | Runs each task's checks over its `reference/` tree, which must pass, and its `negative/` trees, which must fail the checks they name; every check must be named by at least one negative tree | no |
| `plan` | Refuses a patch that sets a setting the runner owns; assembles both arms as a run would, records what each arm built, and refuses when the arms differ outside the declared lever or assemble to the same agent | no |
| `run` | Plans, then runs the trials one at a time, each in its own process with its own home, config and database; checks that each trial ran the agent `plan` assembled; collects the evidence | yes |
| `grade` | Triage, checks and metrics for every trial, from the evidence alone; a trial whose evidence cannot be read or names another trial is left out, and the others are graded | no |
| `report` | Pairs the arms by task and repetition, as the plan lists them, and compares them | no |

`run` and `grade` share only the files in the output directory (`bundle.py`
describes them), so a finished run can be graded again after a check changes.
`plan` records two digests per task. One covers what the agent was given: the
turns, the scenario and the uploaded seed files. `run` computes it again before
each trial and stops when it changed, so both arms get the same inputs. When it
differs at grading time the evidence answers another question, and the task's
trials become `eval_error`. The other covers the checks, `probe.py` and
`hidden/`. When it differs the trials are graded with the current checks, each
grade carries the flag `grader_changed`, and the report names the task in a
caveat. The probe that runs is compiled from the bytes that were hashed, never
from a cached `.pyc`. The scripts of the scripted model are in neither digest;
`run` copies them to `scripts/` in the output directory and plays the copies.

The two arms of a pair run back to back, and the arm that goes first alternates
between repetitions, so provider drift over time does not line up with one arm.
A trial has one deadline for all its turns, and no turn starts after it.

## Reading a report

A check looks at the final state: the files in the thread's user data and the
delivery the run recorded. How the agent got there (turns, tool errors, tokens,
cache reads, wall time) is reported per arm and never decides a pass.

Token totals come from the Gateway's run records, so they include subagents
and middleware, whose calls are not in the lead agent's event stream. The call
count is the run records' count. A subagent adds its tokens there and no call,
so read the count as a lower bound when subagent or middleware tokens are above
zero. The cache hit ratio is the lead agent's own: cache reads over the lead
agent's input tokens.

A missing count is not a zero. The grader compares each run record with the
responses in that run's events. When the record is missing, has no usage or
reports less than the events show, it keeps the larger figure as a lower bound
and the grade carries the flag `usage_incomplete`. The report leaves such a
pair out of every cost column, counts the pairs each cost is computed over, and
says so in a caveat.

Before a trial is scored it is triaged:

| Triage | Meaning | In the pass rate |
| --- | --- | --- |
| `behavior` | The agent had a fair attempt | yes |
| `budget` | The run was stopped at the wall budget or on a turn, token or loop limit, or it used more than `budget.max_tokens` | yes |
| `blocked` | The provider or the harness prevented a fair attempt: a provider failure, a retry that was still pending when the wall budget ran out, a harness error, an interrupted or killed trial process, an interrupted model stream, or evidence that is incomplete or unreadable | no |
| `eval_error` | A check failed to run, the task no longer loads, what the agent was given changed after the run, the trial's record names another trial than its directory or the plan does, or the script of the scripted model was at fault | no |

A `budget` trial is graded by its checks like any other, on the state it left
behind. A trial with several turns stops after a turn that hit a limit or was
interrupted, and that turn decides its class.

A completed trial, and a trial stopped at the wall budget, needs for each of
its runs a run record, a `run.terminal` event and a `run.delivery` event, all
on the trial's own thread, and the copied user data must match its manifest.
Otherwise the trial is `blocked` as incomplete evidence, with a flag that names
what is missing.

A failed model call is `blocked` when DeerFlow's own model error handling
classified it as a provider failure: authentication, quota, rate limit, a
transient or transport error, an empty response, admission, or an open circuit
breaker. That classification is the marker on the last message of the thread
state, which the trial collects, and the state counts only when it names the
trial's own thread. A failure that a retry recovered excludes nothing. A trial
that ran out of wall time while such a retry was pending is `blocked`, not
`budget`. When the state of a failed run was not collected, the events decide
only for a known provider or transport error; otherwise the trial is `blocked`
as incomplete evidence, because the failure cannot be attributed. The wording
of an error message never makes a failure the agent's.

A context overflow stays a failed attempt. So does an error that DeerFlow could
not classify, such as a request the provider rejects with a 400: a harness
lever can itself cause such a request, and excluding it would hide exactly the
effect under test. These trials carry the flag `model_error_unclassified`. The
report counts them per arm and asks the reader to look at `gateway.log`,
because a broken model setup produces the same error in both arms.

The report takes its pairs from the plan in `experiment.json`: the planned
tasks, the two arms and the planned repetitions. A grade row that the plan does
not list is shown under `unexpected_rows` and takes no part. A pair is excluded
when either side is `blocked` or `eval_error`, was not run or was not graded,
when one trial has two grade rows, when the two arms were graded with different
checks, or when both arms ran the same assembled agent. Every number that
compares the arms (pass rates, mean cost per trial, the per-task counts and
labels) is computed over the included pairs only, so both arms are measured on
the same tasks and repetitions. The trial inventory at the top counts all
planned trials that have a grade and compares nothing. A run that stopped early
does not read as a complete one: its missing pairs are excluded pairs and a
caveat counts them. The report also shows how many trials each arm lost and
why, and says so when the two numbers differ, because uneven exclusion selects
the sample.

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
  seed/uploads/      files uploaded to the thread before the first turn: the
                     regular files directly in it whose names start without a dot
  hidden/            expected values; a trial never sees this directory
  probe.py           functions for `python` checks
  reference/         a user-data tree every check accepts
  negative/<case>/   a tree with an expect.json naming the checks that reject it
```

State the output path and shape exactly in the prompt, so a correct agent
cannot fail on a guess, and make a probe as strict as the prompt and no
stricter. A probe treats a duplicate key, `NaN`, a number out of range and a
malformed row as a wrong answer, and returns a result for any file an agent can
write instead of raising. Give every task at least a wrong value, a malformed
file and a missing file among its negative cases, name every check in at least
one of them, and run `validate-tasks`, which also reports a file under `seed/`
that is not uploaded. Label synthetic data as synthetic. To run a task with the
scripted model, add `scripted/<id>.yaml`. A script step can also fail the way a
provider does; `scripted_model.py` lists the forms.

## Add an experiment

Name the lever, patch it in both arms and nowhere else. A lever is a path of
keys, so write a nested setting as nested keys; `plan` refuses a top-level key
that `config.yaml` does not have. `plan` shows the resulting difference between
the assembled agents in `descriptor_diff`; read it before a paid run. The
baseline config keeps the product defaults except for the pins in `config.py`.

A patch cannot set a setting the runner owns, because the comparison or its
evidence depends on it. `config.RUNNER_OWNED` lists them with the reason for
each: the stores, the run events, the sandbox, the skills path, memory, title
generation, extensions, guardrails and the other places that reach a model
outside `models:`. Memory and title generation are therefore not levers in this
version. `plan` also refuses a lever that leaves the description of the
assembled agent unchanged, such as a retry delay: nothing would then show that
the lever took effect.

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
  agent only, so subagent usage is covered with DeerFlow's own collector and
  journal classes and not with a subagent run on a real Gateway.
- No experiment can add an MCP server or an extension, because the runner owns
  both settings. A lever whose effect depends on MCP tools, such as tool search,
  changes only a policy entry of the assembled agent in this version.
- With one repetition the control arm always runs first; the order alternates
  only between repetitions.
- The system prompt carries the current date, so the two arms of a pair that
  runs across midnight differ in it.
- The runner owns the settings that build a model outside `models:`. Any other
  setting that names a class to load runs that class's code, and the runner
  does not check what it does.
- The `llm.error` event carries the class and the message of an error and no
  status code. A trial that runs out of wall time during a retry is recognised
  as a provider failure by the error's class or by an HTTP status in its
  message, and stays `budget` otherwise.
- A live run has not been exercised. The provider-failure triage is tested on
  failures the scripted model raises through the real Gateway, not on a real
  provider's errors.
- `--live` gates model calls. A tool or MCP server that reaches the network is
  not gated.
- A killed or interrupted trial takes its whole process group with it on POSIX.
  On Windows only the trial process is killed.
- Three readings depend on DeerFlow internals and not on a public contract: the
  assembly descriptor, which the trial captures while the agent is built; the
  fallback marker on the last message of the thread state, which says why a
  model call failed; and the paths in the state's thread data, which tie the
  state to the trial's thread. A change to the first fails loudly in `plan`. A
  change to the third shows as failed runs that are `blocked` with the flag
  `state_unverified`. A change to the second is silent: a provider failure then
  carries no marker and most such trials are graded as failed attempts. The
  tests that fail a model call on a real Gateway assert the marker and the
  paths, so run `make test-benchmark` after a change to the model error
  handling or to the thread data.
