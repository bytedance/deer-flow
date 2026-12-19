# Agent task evals

This benchmark runs matched tasks through the real Gateway, including its
journal and middleware. Compare one configuration or context setting,
two versions of one public Skill body, or a reviewed Harness patch. Inspect
delivery, stored state and declared observations alongside paired success
rates, token use and elapsed time. The public examples use scripted model
responses and synthetic inputs.

Start with the [v0.1 A/B guide](../../../docs/AGENT_TASKS.md) for setup, a
context example, all eight experiments and the no-provider CI job.

## Concepts

- A **task** defines the input, turns, checks and evidence for one scenario.
  It lives in `tasks/<id>/` and judges both arms by the same rules.
- An **experiment** selects the change, shared environment, tasks, model and
  repetitions. The examples live in `experiments/<name>.yaml`.
- A **trial** runs one task on one arm for one repetition. A **pair** compares
  control and treatment for that same task and repetition. If either trial
  is blocked or unscorable, both leave the comparison.

## Run

From `backend/`:

```bash
OUT=$(mktemp -d)
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks validate-tasks
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks plan smoke
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks run smoke --out "$OUT/smoke"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks grade "$OUT/smoke"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks report "$OUT/smoke"
make test-benchmark
```

### Preview an experiment

`plan smoke` shows which task and arm the Gateway is assembling. In a terminal
the progress line updates with elapsed time. In a log each stage gets its own
line on stderr. The final summary on stdout describes the comparison from the
plan it froze:

- `Setting` is the kind of intervention and the declared lever with the value
  of each arm. A value that is not a number, a boolean or null is shown as
  `(hidden)`, and an arm without an override as `inherited`.
- `Changed` lists the files of a Harness source patch or of two Skill
  revisions.
- `Assembly` lists the descriptor paths that differ between the assembled
  agents. The smoke experiment changes the deferred-tools policy.
- `Fingerprints` compares the two arms' previews for each task. A source patch
  can change Harness files and leave the assemblies equal when the frozen
  policy allows it; the line then says so.
- `Environment` is the frozen profile: its provider, the CPU and memory limits
  of a Docker profile and its pinned dependencies. A plan without this record
  shows no such line.
- `Run mode` is scripted, live or mixed, from the models after the task and
  arm overrides. A live or mixed plan can incur provider charges whatever the
  batch is called.

The progress counter covers one assembly per task and arm. The trial count
also includes repetitions and describes a future `run`. No trial runs during
`plan`. Replace `NEW_DIR` in the suggested command with a new or empty directory
outside the repository. `run` builds its own plan.

Scripts that previously parsed the default JSON output should use
`plan smoke --json`. This prints the full record without progress messages.
Either format accepts `--out` to save the same plan files.

`smoke` uses the scripted model and calls no provider. It checks the pipeline
and measures nothing. An experiment in which any trial would call a provider
needs `run --live`.

### Follow a run

`run` first checks the inputs, shows the model mode, the tasks and the trial
count, then stages the inputs and assembles each agent. When the plan is ready
it shows the same setting, assembly, fingerprint and environment lines as
`plan`. The trial counter starts
after the plan is ready. For example, one task with two repetitions needs
two assemblies and four trials.

In a terminal, stderr shows the active arm, repetition, task, Gateway phase,
turn and elapsed time, plus up to four recent trials. The CLI samples
`progress.json`, so a short phase may finish between updates. Progress
counts every recorded trial, including timeouts and harness errors. ETA
appears after two trials and uses their mean elapsed time, excluding planning.
Redirected stderr and `TERM=dumb` get plain stage messages instead of animation.

The stdout summary compares each arm's execution counts, mean trial wall time
and token totals. **Completed** means the harness collected evidence. Use the
suggested `grade` command to check task outcomes. The `Fingerprints` line of
this summary counts the trials whose agent matched the preview of their own
arm. That is a different fact from the plan's comparison between the arms. The
summary shows up to five issues with paths to their Gateway logs, and the
trials that did not start or left no record when the run is not complete.

Tokens update when a trial finishes. Scripted counts are estimates. A
`>=` prefix marks a lower bound and `N/A` means usage is unavailable.
These raw totals include all recorded trials. Use `report` for the comparison
over graded pairs.

For automation, `run smoke --out NEW_DIR --json` suppresses progress and
writes one summary to stdout. It includes `planned`, `started`, `recorded`,
`not_started`, `interrupted`, `overall`, `arms`, `fingerprints` and the full
`issues` list. Check `usage_complete` alongside `total_tokens`, which is
`null` for unavailable usage. Diagnostics still go to stderr. A rejected
experiment exits with 2 before producing a summary. A run with only harness
errors exits with 1. For a partial failure, inspect the counts even on exit 0.

### Grade a run

`grade DIR` checks the trials in a run directory offline. Progress goes to
stderr, with a running counter in a terminal and a short stage log in a pipe.
The summary on stdout shows how many trials were planned and found, the
verdicts by arm and how many checks passed on scored trials. A budget stop
still gets a verdict. Blocked trials and evaluation errors are unscored.

`Found` counts all trial directories, including those with a broken seal.
With a plan, the summary matches each directory by task, arm and repetition.
It shows `Missing` for planned trials without a directory and `Not in plan`
for extra directories, omitting each count when it is zero. An extra directory
can make `Found` equal `Planned` even when a planned trial is missing.

The evidence line counts trials that passed seal and identity checks. A trial
can pass both and still lack enough evidence to score. Without a plan the
grader uses the task library and cannot verify the run.

A check that failed in both arms of the same task is listed under `Checks
failed in both arms`, across repetitions. This states a fact about both arms.
It establishes neither a grader fault nor an effect of the setting.

The summary points to the first five failed or unscored trials. Use
`grade DIR --verbose` to see every issue, failed check IDs and kinds, trial
flags, available receipts and manifests, and the planned and replacement
grader digests when they differ. Check details and exception messages can
contain private data, so Grade leaves them in the `grades.jsonl` file named
in the summary.
Use `--tasks DIR` to supply corrected checks. Inspect any changes flagged
beside the grader source before comparing the arms.

`grade DIR --json` prints one summary without progress. It cannot be combined
with `--verbose`. The top-level keys are

- `experiment`, `out`, `grades_file`, `has_plan`, `planned`, `found`,
  `missing`, `unplanned` (directories outside the plan)
- `passed`, `failed`, `unscored`, `arms`, `checks_passed`, `checks_run`
- `verified`, `unverified` (counts by verification failure flag)
- `grader_source` (`staged`, `override` or `library`), `tasks_dir`,
  `grader_changed`, `task_changed`, `task_changed_during_grading`
- `issues` (all failed or unscored trials, including failed check IDs, flags
  and directories) and `stray_directories`.

Without a plan, `experiment`, `planned`, `missing`, `unplanned` and
`verified` are `null`. Ignored directories are also named on stderr.

Exit 0 means `grades.jsonl` was written, even when every trial was unscored.
Exit 1 signals a grading failure. Invalid usage or input exits with 2.
A missing or non-directory run path, a run without trial directories or an
invalid `--tasks` directory leaves any prior grades intact. An interrupt exits
with 130. Grades are replaced atomically at the end, so an interrupt before
replacement leaves them unchanged. If you interrupt the summary, the command
tells you that it wrote `grades.jsonl`.

### Read a report

`report DIR` pairs the graded trials by task and repetition and prints a
one-screen summary. `Coverage` counts the planned pairs, the pairs with
trials, the included pairs and the included pairs with complete usage. The
`Environment` line and, with `--verbose`, the capabilities, network and image
IDs come from the plan the report was built from.

When the plan asked for observers, the summary shows the coverage of each
evidence type over the planned trials. Zero calls observed, a missing
observation, a partial capture and a failed verification are different
states, and an optional observer that was unavailable was never selected.
Evidence of host events, such as `context_compaction.v1`, reports a zero as
zero events confirmed by the run journal and the stored state.
`--verbose` lists the manifests of the trials with a gap. A report of an old
run without these records leaves the lines out.

The reading notes keep the sample-size limits: fewer than three repetitions
per task or a small paired difference is not evidence of a difference, and a
single pair is exploratory.

### Versioned archive

`pipeline`, `plan --archive`, `run --from-plan`, `grade --archive` and
`report --archive` print the same progress and summaries with the paths of
the archive, followed by an `Archive flow` block and one next step. See
[Versioned execution batches](../../../docs/AGENT_TASKS.md#versioned-execution-batches).

### Credentials and isolation

Credentials are environment references such as `$OPENAI_API_KEY`, because the
config and the run context of every trial are written to the output directory.
`plan` refuses a literal value anywhere below a key that names a credential,
every literal value in a mapping of headers, a `Bearer ...` value and a URL
with user info, in the model block, every config patch and every run context.
A number or a boolean under a credential key is refused like a string. A key
that counts tokens, such as `max_tokens`, takes a number. The check prefers a
wrong refusal to a leaked secret: a refused value that is not a secret goes
into a variable all the same. DeerFlow resolves a `$NAME` only when it is the
whole value, so the variable holds the whole header or the whole URL.

The Gateway resolves a reference before it builds the agent, so the value
reaches the description of the assembled agent and can reach a log line. The
runner replaces every referenced value by its `$NAME` in each file it leaves
under the output directory, and the assembly fingerprint is computed after that
replacement. A file that is not text and holds a value, such as the trial's
database after a provider error, is deleted and named in `gateway.log`. The
credentials in an inherited proxy variable, and the user info and password of
a referenced URL, are replaced the same way. `plan` refuses a referenced
variable whose value is shorter than eight characters, because replacing it
would rewrite unrelated text: write a value that is not a secret into the
config as it is. The replacement finds a value as it is written and as JSON
escapes it. It does not find another encoding, such as base64.

The staged tasks and scripts are never rewritten. `plan` refuses an experiment
when the value of a referenced variable occurs in one of them. A trial record
lists in `redacted_files` every file of its directory that the replacement
changed. A file under `user-data/` in that list is no longer what the agent
wrote, and `grade` leaves that trial out.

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

An output directory belongs to one execution. `plan` gives the execution an id
and copies each task and script into `staged/`. `run` and `grade` read those
copies, after checking them against the digests in the plan, so a change to
`tasks/` during or after a run reaches neither arm and neither grade. `run`
writes `seal.json` as the last file of every trial directory, over the files a
grader reads. `grade` reads a trial only while its seal holds, and `report`
counts a grade only while it names the plan and the seal that are there. A
trial directory from another run of the same experiment, a file edited, added
or lost after the run, a changed plan and a symbolic link in `user-data/` each
leave the trial out as an `eval_error` with the flag `seal_broken`. This guards
against accidents. It is not a signature: whoever rewrites the evidence, its
seal and the plan together is not detected.

Ctrl-C during `run` ends the running trial's process group and records the
trial as a harness error (`Interrupted`). If the process already exited, its
result stands. Even if you press Ctrl-C again, the runner finishes redacting
and sealing the trial before exiting with 130. This guarantee applies with
Python's default SIGINT handler, and callers that ignore SIGINT or install
their own handler keep that behavior. Trials that never started have no
record, and the report lists their pairs as planned and not run.

## Python API

From `backend/`, use the same stages without starting the CLI. The following
example runs offline with the scripted model in a new output directory.

```python
from pathlib import Path
from tempfile import mkdtemp

from scripts.benchmark.agent_tasks import core

spec = core.load_experiment(core.resolve_experiment("smoke"))
tasks = core.load_tasks(spec.tasks)
out = Path(mkdtemp(prefix="agent-tasks-"))

preview = core.plan_experiment(spec, tasks)  # Optional, makes no model calls.
events = []
records = core.run_experiment(spec, tasks, out=out, progress=events.append)
summary = core.summarize_run(out, records)
grades = core.grade_experiment(out)
report = core.build_report(out)
```

The preview and the run have different execution IDs. The run creates its own
plan and returns `TrialRecord` objects in execution order. `summarize_run` uses
the run's saved plan and computes execution counts and token totals. A model
that calls a provider requires `live=True` on `run_experiment`.

Both planning and execution accept an optional `progress` callback receiving
`ProgressEvent` objects. A `planned` event carries the run's plan. Each
`trial_finished` event carries the record after the parent has sealed the
evidence. The callback runs synchronously, so keep it short. When a trial is
interrupted, the runner delivers its record before re-raising `KeyboardInterrupt`.

`grades, summary = core.grade_with_summary(out, progress=events.append)`
grades once and returns the same verdicts as `core.grade_experiment(out)`
alongside a `GradeSummary`. Use `summary.data()` for the JSON-ready result.
With no trials, `grade_with_summary` skips the write by default and
`grade_experiment` writes an empty file. Both accept `tasks_dir=` and an
optional `progress=` callback. Grading events carry only the phase, experiment
name, counters and directory key.

`build_report` also takes an optional `progress` callback. Its events name the
step (`report_reading`, one `report_verifying` per grade row with `current`
and `total`, `report_pairing`, `report_computing`, `report_analyzing`,
`report_saving`) and carry counters only, never a grade row, a record or text
from a trial. Nothing is written before `report_saving`.

## Code layout

| Package | Responsibility |
| --- | --- |
| `cli/` | Parse commands, call the Python API, render progress and format results. |
| `core/` | Define the experiment and evidence contracts, plan and schedule trials, aggregate usage, grade and compare results. |
| `core/grade_summary.py` | Count verdicts, verification failures and grader changes for the CLI and Python callers. |
| `cli/presentation/grade.py` | Render grading progress, verdicts and issue details. |
| `runtime/` | Assemble agents, launch and end workers, drive the Gateway, run the scripted model and seal evidence. |

`cli/presentation/report.py` names the `report` stages and renders its summary
from the dict that `build_report` returns.

Only `core.plan` and `core.run` start runtime work. Workers share the
`spec`, `config`, `bundle` and `progress` modules with the orchestrators.
The workers never import orchestration or terminal code directly. The CLI
reads progress through core and owns the terminal refresh timer.

Use `core` for new Python callers. The top-level `trial.py` keeps the
worker command stable. `scripted_model.py` retains the model address used
in YAML, and `bundle.py` and `checks.py` keep the probe imports in previously
staged tasks working. Changing those staged files would invalidate their
digests.

## Stages

| Stage | What it does | Calls a model |
| --- | --- | --- |
| `validate-tasks` | Runs each task's checks over its `reference/` and `positive/` trees, which must pass, and its `negative/` trees, which must fail the checks they name; every check must be named by at least one negative tree; reports a seed file the Gateway would not store | no |
| `plan` | Refuses a patch that sets a setting the runner owns, a seed file the Gateway would not store and a script that cannot be played; previews each arm and checks the differences under the selected intervention policy. Configuration requires distinct assemblies. A source experiment may have equal assemblies if its verified source trees differ. With `--out`, stages the tasks and scripts | no |
| `run` | Plans, then runs the trials one at a time, each in its own process with its own home, config and database; checks that the Gateway stored each seed file as it was staged and that each trial ran the agent `plan` assembled; collects the evidence and seals it | yes |
| `grade` | Checks each trial's seal, then triage, checks and metrics from the evidence alone, with the staged copy of the task; a trial whose seal does not hold or whose evidence cannot be read is left out, and the others are graded | no |
| `report` | Pairs the arms by task and repetition, as the plan lists them, counts the grades that still name the plan and the seal, and compares them | no |

`run` and `grade` share only the files in the output directory (`core/bundle.py`
describes them), so a finished run can be graded again without a model call.
`plan` records two digests per task. One covers what the agent was given: the
turns, the scenario, the budget and the uploaded seed files. The other covers
the checks, `probe.py` and `hidden/`. Before each trial `run` checks the staged
copy of the task against both and stops when it changed. `grade` checks it
again, and a copy that no longer has the planned digests makes the task's
trials `eval_error` with the flag `task_changed`. `grade` grades every trial of
a task with one private copy of it, so a file that changes while it runs cannot
give the two arms of a pair different answers. The probe that runs is compiled
from that copy, never from a cached `.pyc`.

To grade a finished run with checks that were fixed afterwards, name the fixed
tasks: `grade <dir> --tasks <tasks-dir>`. What the agent was given must still
be the planned input. Each grade then carries the flag `grader_changed`, and
the report names the task in a caveat.

The scripts of the scripted model are in neither task digest. `plan` loads
every script and refuses one that cannot be played, stages them in
`staged/scripts/` and records a digest of each; a trial plays the staged copy.

The two arms of a pair run back to back, and the arm that goes first alternates
between repetitions, so provider drift over time does not line up with one arm.
A trial has one deadline for all its turns, and no turn starts after it. Every
run is started with the step limit `budget.max_steps`, 1000 unless the task or
the experiment sets less, as the web UI sends it. A run without that value
gets the Gateway's default of 100 graph steps, which a real model spends in
about six calls.

## Reading a report

For a planned run, `report.md` shows the declared values, changed assembly
paths, included pairs, failed checks and selected numeric observations.
Follow the trial and grade links to inspect the underlying private files.
See [CI policy and fields](../../../docs/AGENT_TASKS.md#read-a-result-and-use-it-in-ci)
for the machine-readable `trial_checks` rows and verification of a specific
version. A successful stage can still leave zero valid pairs.

`report <dir>` writes `report.json` and `report.md` into the output directory
and prints a one-screen summary on stdout. Progress goes to stderr: in a
terminal one line that updates, in a log one line per stage and about ten
count lines for the check of the grade rows, whatever their number. With a
plan that check hashes the sealed files of every trial again and is the slow
step; without a plan no row is checked against a trial.

The summary answers three questions: can the paired coverage be trusted, how
far apart are the arms, and which pairs are worth a look.

- The title gives the experiment, the included pairs out of the planned pairs,
  and how many of them count for cost. **Coverage** splits the planned pairs
  into those with trials, those included and those counted for cost.
- Without a plan the title says `No plan` instead of a name, because the name
  would come from unverified grade rows, and Coverage counts the pairs that
  grade rows name, since nothing then says that their trials exist.
- **Setting** is the line `plan` and `run` print, from the plan's spec. It says
  "unknown" for evidence without a plan.
- The table compares the pass rate over the included pairs (the delta is
  treatment minus control, in percentage points) and the mean tokens and wall
  time per trial over the cost pairs only (the delta is the relative change).
  `N/A` marks a figure that cannot be computed or is not a finite number; it is
  never a zero. Without an
  included pair no comparison is printed, and without a cost pair the cost
  rows say why they are missing.
- **Pair outcomes** counts the four outcomes of an included pair and the
  excluded pairs, with the main reasons for exclusion. Then up to three pairs
  that only treatment passed and three that only control passed, each with
  the two trial directories to open. A directory is shown only when it exists
  inside the output directory; otherwise the line says there is none.
- **Reading notes** are the report's own caveats, every one of them, and a
  note when the plan uses the scripted model for every trial (the run checks
  the pipeline, not a model, and its usage is an estimate) or for some of
  them. The note describes what the plan configures, from the plan's spec and
  the staged tasks as `plan` resolves them. A plan without tasks, or a staged
  task that no longer has its planned digests, gets no note.

`--verbose` adds the comparison per task, the pair outcomes as bars, every
excluded pair with its reason, the rejected grade rows, how many trials have
notes, and, when there are unclassified model errors, their status codes and
error types and the comparison without those pairs. The flags of the trial
notes can hold a run's stop reason as the evidence wrote it, so the summary
points to "Trial Notes" in `report.md` and to `grade --verbose`, which lists
those trials with filtered flags. An error type is shown only when it has the
shape of a type name, and a status code only when it is an integer. The
summary holds names, ids, counts, reasons the harness composed and paths, and
no text from a trial. Open a trial's files for the rest.

For scripts, `--markdown` prints `report.md` (what `report` printed before it
had a summary) and `--json` prints `report.json` as written. Both print one
document and no progress, and `--verbose` cannot be combined with either.

`report` exits with 2 and writes nothing on a wrong input: the directory does
not exist or has no `grades.jsonl` (the message gives the `grade` command to
run), a grade row is not a valid record, or `experiment.json` cannot be read
as a plan, for any reason, a permission error included. It exits with 1 when
reading or writing fails, a permission error on `grades.jsonl` or on the report
files included, and when a figure is too large to compute; such a figure stops
the report before anything is written. It exits with 130 on Ctrl-C. An
interrupt before saving leaves both files as they were; one during saving can
leave them out of step, and the message then says to run `report` again; one
after saving, while the summary is printed, says that both were written.

A task can check delivered files, events, stored state and evidence it
explicitly requests from an observer. The cost columns describe the trials.
A high or low token count alone never decides a pass.

The Gateway's run records include tokens from the lead, subagents and
middleware. Current Gateways also count subagent calls in the parent run.
A middleware usage record may add tokens without a call. In older archives
subagent tokens may contribute no calls either. `lead_turns` counts lead
responses only.

A missing count is not a zero. The grader compares each run record with the
responses in that run's events. When the record is missing, has no usage or
reports less than the events show, it keeps the larger figure as a lower bound
and the grade carries the flag `usage_incomplete`. The report leaves such a
pair out of every cost column, counts the pairs each cost is computed over, and
says so in a caveat. A grade row without metrics is left out the same way.

The cost columns say "no detected usage gap", and that is all the grader can
say. A subagent or middleware call whose provider returned no usage adds
nothing to the totals. The Gateway counts such calls, and the run record it
serves over HTTP does not carry the count. When a counted trial has subagent or
middleware tokens, the report states this limit.

With a provider that caches prompts, the arm that runs first in a pair meets a
cold cache. When any counted trial reports cache reads, the report gives each
arm's cache hit ratio by position in the pair, says how many pairs each arm
led, and asks the reader to compare the arms within one position only. A trial
whose cache reads exceed its input gets no ratio and the flag
`invalid_cache_read`. A zero is measured only when explicitly reported.
If any lead response omits the count, `cache_read_tokens` is null and the
trial is left out of cache aggregates. The report adds `cache_unreported`
and `cache_measured` to that arm's cost fields when this happens. Total
token coverage is independent. Regrade older evidence to distinguish
omitted counts from zeros in grades produced before this change.

The grader assigns one of these outcomes before comparing the arms.

| Triage | Meaning | In the pass rate |
| --- | --- | --- |
| `behavior` | The agent had a fair attempt | yes |
| `budget` | The run was stopped at the wall budget or on a turn, token or loop limit, or it used more than `budget.max_tokens` | yes |
| `blocked` | The provider or the harness prevented a fair attempt: a provider failure, an account or model the provider refuses (HTTP 402 or 404), a retry that was still pending when the wall budget ran out, a run that stopped to wait for a person, a harness error, an interrupted or killed trial process, an interrupted model stream, or evidence that is incomplete | no |
| `eval_error` | The trial's seal does not hold, its evidence cannot be read, a check failed to run, the staged task changed or no longer loads, the trial's record names another trial or another execution than its directory and the plan do, it ran another agent than the plan assembled, redaction rewrote a file the agent delivered, or the script of the scripted model was at fault | no |

A `budget` trial is graded by its checks like any other, on the state it left
behind. A trial with several turns stops after a turn that hit a limit or was
interrupted, and that turn decides its class.

Every completed trial or trial stopped by the wall budget needs exactly one
run record, one `run.terminal` event with the same final status and one
`run.delivery` event per run. All must belong to the trial's thread and
declared run IDs. The copied user data must match its manifest. A missing
or duplicate receipt blocks the trial even when one copy lists the expected
file. A single receipt with an empty list is a valid observation of no
delivery, so the delivery check fails normally. A run stopped at the wall
budget must match the same planned assembly and observation identities
as a completed trial.

A failed model call is `blocked` when DeerFlow's own model error handling
classified it as a provider failure: authentication, quota, rate limit, a
transient or transport error, an empty response, admission, or an open circuit
breaker. That classification is the marker on the last message of the thread
state, which the trial collects, and the state counts only when it names the
trial's own thread and still holds its messages. A failure that a retry
recovered excludes nothing. A trial that ran out of wall time while a retry
was pending is `blocked`. The worker also publishes `run.end` on interruption.
The grader checks the final run status, last lead action and retry warning
together. Without that line a failure of a known provider or transport class still
counts. When the state of a failed run was not collected, the events decide
only for a known provider or transport error; otherwise the trial is `blocked`
as incomplete evidence, because the failure cannot be attributed. The wording
of an error message never makes a failure the agent's.

A run that ends `waiting_for_input` is `blocked` with the flag
`waiting_for_input`: it stopped for an answer no trial gives. `plan` refuses
the setting that causes it, tool approval, so this is a second guard. An agent
that asks its own clarifying question ends its run normally and is graded.

A context overflow stays a failed attempt. So does an error that DeerFlow could
not classify, such as a request the provider rejects with a 400, 413 or 422: a
harness lever can itself cause such a request, and excluding it would hide
exactly the effect under test. A 402 and a 404 are the exception. They say
that the account or the model name is at fault, and the trial is `blocked`.
The trials that stay carry the flag `model_error_unclassified`. Nobody can
tell from the evidence whose failure such an error is, so the report shows
both readings: the main tables count these trials, a second set of the same
tables leaves out every pair that holds one, and a list names each trial with
its status code and error type. Look at `gateway.log` when the two sets
differ, because a broken model setup produces the same error in both arms.

The report takes its pairs from the plan in `experiment.json`: the planned
tasks, the two arms and the planned repetitions. A grade row takes no part and
is shown under `unexpected_rows` with its reason when the plan does not list
it, when it was graded under another execution (`foreign_grade`), when its
trial directory is gone or was sealed again since (`stale_grade`), or when
another row names the same trial (`duplicate_grade`). A pair is excluded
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
the sample. A trial whose process exited with a code other than zero beside an
acceptable record is graded and carries the flag `nonzero_exit`.

Evidence without a plan can still be graded, which is how the tests build
theirs. Its report says first that the evidence has no plan and was not
verified. A sealed trial whose plan is gone is left out like any other trial
whose seal does not hold.

Each task carries labels: `no-lift`, `negative-delta`, `control-saturated`
(control passed every repetition, so the task cannot show an improvement),
`treatment-saturated` and `flaky`.

Fewer than three repetitions, or a difference under three percentage points, is
not evidence of a difference. The report says so and computes no significance
test.

## Add a task

Choose the checks and evidence that answer the experiment question. Use
`precondition: true` for a check whose failure means a planned scenario
was missed. The grader marks it `eval_error` with `scenario_missed`.
Use an ordinary check for a behavior that should count as a failure. A check
can name numeric and boolean observations in `report_fields`, using dotted
paths within its `fields`. Missing readings are reported as `n/a`.

```
tasks/<id>/
  task.yaml          prompt, checks, budget (see spec.py)
  seed/uploads/      files uploaded to the thread before the first turn: the
                     regular files directly in it whose names start without a dot
  hidden/            expected values; a trial never sees this directory
  probe.py           functions for `python` checks
  reference/         a user-data tree every check accepts
  positive/<case>/   more trees every check accepts: right answers in another form
  negative/<case>/   a tree with an expect.json naming the checks that reject it
```

State the output path and shape exactly in the prompt, so a correct agent
cannot fail on a guess, and make a probe as strict as the prompt and no
stricter. A probe treats a duplicate key, `NaN`, a number out of range, a
malformed row and a file that is too large or nested too deep as a wrong
answer, and returns a result for any file an agent can write instead of
raising. It compares an identifier as it is written, without trimming, and a
number in plain decimal digits: `1_0` and a padded value are wrong. A value
that the seed data gives exactly is compared exactly, so `1400` and `1400.0`
pass and `1400.0000000005` does not. A byte order mark is encoding and not
content. Cover each check in at least one negative case. For deliveries,
include wrong, malformed and missing files. For observation tasks include
wrong behavior with valid evidence and a missed scenario where relevant.
Put valid alternatives under `positive/`. Run `validate-tasks`,
which also reports a file under `seed/` that is not uploaded and a seed file
whose name the Gateway would not store. Label synthetic data as synthetic. To
run a task with the scripted model, add `scripted/<id>.yaml`. A script step can
also fail the way a provider does; `runtime/scripted_model.py` lists the forms.

## Add an experiment

Choose one intervention. A [Skill comparison](../../../docs/AGENT_TASKS.md#compare-the-body-of-a-public-skill)
changes the body of one public `SKILL.md` with identical supporting files.
A [source comparison](../../../docs/AGENT_TASKS.md#trusted-local-source-comparisons)
uses a local baseline and one patch per arm, with null selecting the
unchanged tree. YAML `subject.harness.revision: HEAD` resolves to a full
commit before planning. In both modes the frozen fingerprints still bind
each trial to its own preview.

For configuration or context, name the lever and patch that path in the two arms. A lever is a path of
keys, so write a nested setting as nested keys; `plan` refuses a top-level key
that `config.yaml` does not have. `plan` shows the resulting difference between
the assembled agents in `descriptor_diff`; read it before a paid run. The
baseline config keeps the product defaults except for the pins in `core/config.py`.

A patch cannot set a setting the runner owns, because the comparison or its
evidence depends on it. `config.RUNNER_OWNED` lists them with the reason for
each: the stores, the run events, the sandbox, the skills path, memory, title
generation, extensions, guardrails and the other places that reach a model
outside `models:`; tool approval, which waits for a person; computer use,
which acts on the machine that runs the trial; the step limit; the
authorization provider; and the log level and format, because the grader
reads the trial's log. Memory and title generation are therefore not levers in
this version. Outside `models:`, a patch may name no class other than the file
tools (`config.ALLOWED_USE`): a tool class is imported with Gateway
privileges, and a search or browser tool reaches the network. A patch may
still drop or configure the file tools. `plan` also refuses a lever that
leaves the description of the assembled agent unchanged, such as a retry
delay: nothing would then show that the lever took effect. It decides whether
the arms differ on the values their `$NAME` references resolve to, so two
variable names for one value are no lever.

## Declared evidence

A check can declare `requires: [model_requests.v1, conversation_state.v1]`.
Plan resolves versioned requests before assembly. Run collects approved
observations under `trials/<task>/<arm>/<rep>/observations/` and seals their
manifest. Grade verifies every member before offline checks. Report lists
coverage by trial. See the [offline fixture instructions](../../../docs/AGENT_TASKS.md)
to reproduce the source comparisons.

- `resolve_evidence` merges every requirement and picks a native provider when
  one exists, so a check that needs only `run_events.v1` loads no observer. It
  refuses required evidence without a provider, with an ambiguous or
  unapproved provider, with only another major version, or with a provider that
  does not cover the requested callers, all before an arm is assembled.
  Optional evidence with such a gap is recorded as unavailable with the reason.
- `runtime/collector.py` numbers each caller's logical calls and the attempts
  within one, from the MODEL_LOGICAL and MODEL_PHYSICAL placements, and writes
  digests and counts, never message content.
- `verify_manifest` refuses a record file that is missing, changed, added or
  linked, a record of another trial, and an observer set that differs from the
  plan. Collection and replay both enforce the requested callers (lead by
  default) and the planned position of each model observation.
- `open_evidence` reads only the evidence a check declared. A view is
  `available` (possibly with no records), `unobserved` with the reason, or
  `not_requested`; neither of the last two is an empty list.
- A record identifies a model call (`call`) or a host event (`event`), chosen
  by its evidence id. `context_compaction.v1` is event evidence: its observer
  has a `registration` instead of a placement. The host does not await the
  event, so `core/evidence/compaction.py` confirms the record count against
  the run journal and the stored state, and that each source is a message the
  conversation lost, in the worker and again in Grade. An empty record file
  alone is never a zero. See
  [Compaction observation](../../../docs/AGENT_TASKS.md#compaction-observation).
- A view of event evidence carries `expected` and `basis`, and `view.state` is
  `not_selected`, `missing`, `partial` or `complete`. A complete view without
  records is a confirmed zero. A probe that counts events raises unless the
  view is complete. Grade leaves a check unscored when its evidence is missing
  (`unobserved`) or partial (`partial_evidence`), and Report gives the reason
  and the expected count on the coverage row.

The model-request observer in `tests/support/agent_tasks_observer.py` and the
compaction observer in `tests/support/agent_tasks_compaction.py` are test
fixtures. A production observer ships as its own extension package, and
records from a fixture do not show that one exists.

A scripted task whose middleware under test can drop earlier messages sets
`position: ledger` in its script. See `runtime/scripted_model.py`.
For `summary.markers`, follow the [summary template example](../../../docs/AGENT_TASKS.md#compaction-observation).
Counts stop at the history boundary. A missing count means the scripted
model could not identify the instruction prefix. A measured zero means
the prefix was identified and contained no match.

The fixture observer counts a fixed set of protocol markers, `MARKERS` in
`tests/support/agent_tasks_offline.py`, in every request. The adapter fixes
them for both arms. For `system-prompt-stability` (PR 9171), the control arm
applies the reverse of `71d6e30ca` and the treatment runs the fixed harness.
`system-stable-tool-result` covers an ordinary tool result and a retried call,
and `system-stable-first-durable` covers a tool result that creates the
thread's first durable field. The matching tool call and successful receipt
must share an invocation ID in state and in the observed follow-up request. Each check needs a non-empty system digest and
every contract counted once before it compares digests, and a scenario check
reports a run that missed its case. The lead always binds tools, so requests
without tools are left to the component tests of PR 9171. An offline pass
shows that the prompt stayed the same. Provider acceptance of a thinking
signature remains unverified.

## Limits of this version

- The default profile provides file tools. See [Agent environments](docs/environments.zh-CN.md)
  for the opt-in AIO Docker profiles, offline SQL regression and isolation checks.
  The runner still refuses `interaction: autonomous`.
- `budget.max_tokens` is checked after the trial, not enforced during it, and
  there is no spend cap. Watch a live run.
- The three original artifact deliveries use synthetic inputs and may
  saturate. Source comparisons target specific regressions. The context
  budget cases run two turns through the Gateway.
- The scripted model plays the lead and can supply a synthetic summary.
  Subagent accounting is covered through the collector and journal.
  A scripted delivery with subagents enabled does not demonstrate delegation.
- No experiment can add an MCP server, an extension or a tool class other than
  the file tools, because the runner owns those settings. A lever whose effect
  depends on MCP tools, such as tool search, changes only a policy entry of the
  assembled agent in this version.
- No experiment can set a literal header value, however harmless: every value
  in a mapping of headers is a `$NAME` reference.
- With one repetition the control arm always runs first; the order alternates
  only between repetitions. With a provider that caches prompts the arm that
  runs first pays for the cold cache, so an odd number of repetitions leaves
  the arms' costs slightly uneven.
- The system prompt normally carries the current date. The paired
  [budget fixtures](../../../docs/AGENT_TASKS.md#context-budget-boundary) pin
  the date in both source trees. Other runs may cross midnight.
- The runner owns the settings that build a model outside `models:`. Any other
  setting that names a class to load runs that class's code, and the runner
  does not check what it does.
- A trial that runs out of wall time during a retry is recognised by the
  warning the Gateway logs when it decides to retry. That line is no public
  contract. If its wording changes, only an error of a known provider or
  transport class is still recognised, and a test on a real Gateway fails.
- A trial counts as finished in time when the status request that reports its
  end comes back after the deadline. Telling a late finish from a slow answer
  needs the time of completion from the Gateway.
- The output directory is protected against accidents, not against a person
  who edits the evidence, its seal and the plan together.
- A token total cannot be shown to be complete: a subagent or middleware call
  without usage is invisible in the run record the Gateway serves over HTTP.
- Provider-failure triage is exercised through the real Gateway with
  scripted faults. Live provider behavior and prompt-cache savings require
  their own measurements.
- A config must not reference a variable named like one of the runner's own
  control variables (`AGENT_TASKS_*`): the trial process would read the host's
  value as an instruction to the runner.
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
