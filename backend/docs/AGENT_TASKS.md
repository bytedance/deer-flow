# Agent Tasks paired experiments

Use Agent Tasks v0.1 to compare one change to a configuration setting,
request context, public Skill body or Harness source file set. Run the same
tasks on control and treatment, inspect what the Gateway actually did, then
compare pass rates and cost on matched trials. A scripted model makes the
public examples repeatable without API keys. They demonstrate mechanisms,
execution and delivery. They give no estimate of live model quality.

## First run

From the repository root, use Python 3.12, Git and uv. Initial dependency
installation may need the package registry. Both commands below use the
local Gateway and a synthetic model. No running web stack, Docker, provider
credentials or PostgreSQL service is needed for them. The first command
uses the ordinary runner. The second explicitly enables test observers.

```sh
cd backend
uv sync --locked --group dev --extra postgres
ARCHIVE=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline smoke --batch smoke --archive "$ARCHIVE"
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline compaction-observation --batch smoke --archive "$ARCHIVE"
printf '%s\n' "$ARCHIVE/index.md"
```

Open the printed index and follow each report link. Expect one valid pair
for delivery and two for compaction. In the latter report, look for one
compaction in each `compaction-single` trial and the marker
`active_user_requirements` changing from 0 to 1. The `compaction-none`
trials should have zero compactions and `no_events_confirmed`. A missing
record cannot establish zero. Check the valid and cost pair counts before
reading a delta. A blocked or unscorable trial removes both sides of its
pair. Start with [CI and report interpretation](#read-a-result-and-use-it-in-ci)
for automation.

## Pick a public experiment

Run subsequent commands from `backend/`. Use the two command forms above,
replacing the experiment name. All eight examples are scripted. A pair is
one task and repetition with a valid trial on each arm. The last column
counts passing trials on each arm under the shipped scripts.

| Experiment | Entry point | Additional prerequisites | Valid pairs | Control / treatment |
| --- | --- | --- | ---: | ---: |
| `smoke` | ordinary | none | 1 | 1 / 1 |
| [compaction-observation](#compaction-observation) | test observers | none | 2 | 2 / 2 |
| [context-budget-calibration](#context-budget-boundary) | test observers | clean Harness at HEAD | 1 | 1 / 1 |
| [context-budget-boundary](#context-budget-boundary) | test observers | same HEAD and verified calibration | 3 | 2 / 3 |
| [system-prompt-stability](#system-prompt-stability) | test observers | clean Harness at HEAD | 2 | 0 / 2 |
| [data-dictionary-guidance](#compare-the-body-of-a-public-skill) | ordinary | two local Skill commits | 2 | 2 / 2 |
| [data-dictionary-sql](#shared-agent-environment) | ordinary | both commits, Docker and images | 2 | 2 / 2 |
| [data-dictionary-sql-small](#shared-agent-environment) | ordinary | same, smaller container | 2 | 2 / 2 |

The source comparisons deliberately restore an earlier behavior on control.
A failing control at the expected checkpoint shows that the task can expose
that behavior. The [CLI reference](../scripts/benchmark/agent_tasks/README.md)
and [offline coverage matrix](../scripts/benchmark/agent_tasks/docs/regression.zh-CN.md)
list the contracts and regression tests.

## Compare one context switch

Start from a shipped example or use a private YAML file. The following
switch changes the subagent policy and available tools. The scripted task
uses the same CSV inputs in each arm and exercises delivery. Inspect the
assembly changes to confirm that the switch took effect. To measure
delegation, choose a task that requires a subagent and checks the call.

```sh
CASE=$(mktemp -d)
cat > "$CASE/context-toggle.yaml" <<'YAML'
name: context-toggle
declared_lever: context.subagent_enabled
model: {name: scripted, display_name: Scripted, model: scripted, use: "scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel"}
trials: 1
tasks: [deliver-csv-summary]
arms:
  control: {context: {subagent_enabled: false}}
  treatment: {context: {subagent_enabled: true}}
YAML
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline "$CASE/context-toggle.yaml" --batch smoke --archive "$CASE/archive"
```

For a setting in the application configuration, use a nested `config` patch
on each arm and its path as the lever, as in
[smoke.yaml](../scripts/benchmark/agent_tasks/experiments/smoke.yaml).
For a middleware code change, use [source patches](#trusted-local-source-comparisons).
To add a scenario, define the initial files, turns, trigger, negative
control, required observations and checks in [a task](../scripts/benchmark/agent_tasks/README.md#add-a-task).
The task judges outcomes independently of arm names. The experiment and
its CI policy specify which cross-arm difference to expect.

Configuration experiments use `declared_lever` and two `arms`.
The plan records comparison version 2, the changed paths and the exact sequence of
task, arm and repetition. Odd repetitions start with control. Even ones start
with treatment. A plan needs the assembly fingerprint for each arm of each task.
Two references resolving to the same setting invalidate a configuration
contrast, as do two identical assemblies. Older plans without comparison
metadata retain the original configuration rules.

In the synthetic editing check, both arms write a draft, attempt a blind
overwrite, read the file and submit the final revision. Compare the
`deerflow_write_block` receipts in the tool messages separately from delivery
and final bytes. Successful recovery can leave identical correct files.

## How Plan prepares the two arms

[Planning strategies](../scripts/benchmark/agent_tasks/core/interventions/registry.py)
share a [four-operation contract](../scripts/benchmark/agent_tasks/core/interventions/base.py).
Plan validates the declaration, prepares both arms once and describes the
actual difference before preview. A separate Run verifies the frozen
design without applying the intervention again.

Each [prepared arm](../scripts/benchmark/agent_tasks/core/materials/prepared.py)
carries the checked settings and materials to install before Gateway startup.
Preview and execution share this installation step. FrozenMaterials maps the
existing `subjects`, `previews` and `materials` archive fields back to these
bindings. Workers load the contracts and material handlers only.
The [common comparison code](../scripts/benchmark/agent_tasks/core/comparison.py)
uses each intervention's `rules.py` for archive validation and pairing. Only
planning and pre-run verification load `intervention.py`. Offline grading
never imports the planning strategies.

Each new `experiment.json` records `comparison.policy` in the frozen design.
`policy_version` identifies a trusted local validator for that intervention.
`distinct_assembly` states whether equal fingerprints invalidate the pair.
`descriptor_paths` lists the exact required descriptor differences.
A null value leaves these paths unrestricted. An empty list requires no
differences. Each preview is checked separately before the plan is saved.
The reader rejects unknown versions, missing fields and any difference
from the registered policy. The archive supplies data only.

The outer experiment and archive formats are unchanged. Comparison v1
has no policy field and uses the original policy version 1 for its kind.
Reading or regrading old runs leaves their plans and seals intact. Retain
older validators when adding a policy version. A new default applies to
new plans only. Running an earlier plan still requires its pinned code
and materials.

- `ConfigIntervention` uses the declared config and context overrides.
  Plan and Run both merge the same overrides after the task settings.
  A frozen plan must still list the same paths and distinct assembly
  fingerprints for every task. Only Plan can compare resolved values.
- `SourcePatchIntervention` stages both Harness snapshots from one baseline.
  The comparison lists modules whose resulting bytes differ. A separate Run
  rechecks both staged snapshots and the original local patches without
  applying them again.
- `SkillContentIntervention` freezes one public skill per arm and verifies
  the file manifest before installation and again during grading.

These checks establish which change was prepared. Runtime receipts establish
what loaded. A claim about which branch ran or how it affected the task
needs evidence from the trial and an appropriate check.

## Compare the body of a public Skill

The [data dictionary example](../scripts/benchmark/agent_tasks/experiments/data-dictionary-guidance.yaml)
uses the two commits on either side of [#9194](https://github.com/bytedance/deer-flow/pull/9194).
Both Git objects must already be available locally. Check the two commits
before running any data-dictionary example. A shallow checkout can lack them.
Fetch the required upstream history during setup. Plan reads trusted blobs
directly without a checkout, network fetch or working-tree fallback.

```sh
git cat-file -e '56c5587d97642e2adecab7acf131454703cdf5c1^{commit}'
git cat-file -e '460ff9870b84d72bc22dcb0e7c239617b27a6444^{commit}'
```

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

Keep a shared model, task list and trial count. Omit `subject` and arm overrides.
Plan freezes the complete directory under
`staged/materials/<arm>/skills/public/<skill>/` and records each file's SHA-256,
the full revision and the activation text digest in `experiment.json`.
Both arms must have identical front matter and supporting files, including
scripts. The body must differ. Links, missing files and a second changed
file invalidate the comparison. Plan scans all staged files for referenced
secret values before invoking either preview.

Preview and Run install verified copies into separate, initially empty skills
directories. Each preview must expose exactly the selected skill. Only
`effective_policies.skill_catalog_hash` may differ in the descriptors.
Run compares the actual assembly fingerprint with its preview. Grade checks
the frozen bytes and any recorded activation against the expected name,
category and content digest. A mismatch excludes the trial from pairing.
Availability alone does not show that a skill was invoked.

Run this offline example from `backend/` with a fresh archive directory.

```sh
ARCHIVE=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline data-dictionary-guidance --batch smoke --archive "$ARCHIVE"
```

The [revenue task](../scripts/benchmark/agent_tasks/tasks/revenue-definition/task.yaml)
explicitly invokes `/data-analysis`. Both arms receive the same synthetic orders
and business dictionary. The script fixes the tool calls. Grade checks delivery,
per-order amounts (192 and 144 yuan), the 336 yuan total and a constrained SQL
template. For a smoke acceptance, also inspect `events.jsonl` for the matching
`middleware:skill_activation` and a successful dictionary read before the
first SQL write. Match the read by tool call ID, including its result.
These checks exercise isolation and evidence collection. The example grants
no shell access, executes no SQL and cannot measure how the guidance changes
a model's decisions.

## Shared agent environment

An experiment selects a reviewed [environment profile](../scripts/benchmark/agent_tasks/docs/environments.zh-CN.md)
for both arms using `environment: {profile: data-analysis-v1}`. The default
`local-files-v1` provides file tools. The `data-dictionary-sql` and
`data-dictionary-sql-small` experiments run the same SQL task on isolated
AIO Docker with 2 CPUs and 4 GiB or 1 CPU and 2 GiB, respectively.
Follow the [image setup and SQL commands](../scripts/benchmark/agent_tasks/docs/environments.zh-CN.md#复现-9194).
Image preparation can need registry access. Trials use the resolved local
images with isolated networking. Grade checks the query template without
executing submitted SQL. It accepts `100`, `100.0` or `100.00` as the
divisor and verifies the two exported rows separately. Plan freezes the
profile and image IDs for offline grading.

A task declares its `sandbox` and optional `requires` list. For example,
`revenue-sql` requires `python.duckdb` and `python.openpyxl`. Plan checks every task against the
shared profile before preflight. AIO checks only the selected capabilities
and exact `versions` pins in one temporary container with networking disabled.
To check a preinstalled module, declare `python` and `python.<import_name>`
in the reviewed profile. Ordinary imports require no runner changes. Generic
version pins require Python 3.10+ and one unambiguous distribution per import.
DuckDB, OpenPyXL and SQLite retain their functional checks. Run a full trial
to verify AIO startup and tool access when registering a new image.

## Trusted local source comparisons

Keep the usual model, tasks and trials. Replace the lever and arms with a
local Harness revision and one reviewed intervention. Patches are relative
to the experiment YAML. Use a full commit ID or write `HEAD` in the YAML
to resolve the current checkout when loading it. The frozen design always
contains the full commit ID. The Harness files must match that Git tree,
including on a shallow checkout. Skill revisions still require full IDs.
For example, supply your own `patches/reviewed.patch` for this template.

```yaml
name: synthetic-source
model: {name: scripted, model: scripted, use: "scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel"}
tasks: [deliver-csv-summary]
trials: 2
subject:
  harness: {revision: HEAD}
intervention:
  type: source_patch
  control: {patch: null}
  treatment: {patch: patches/reviewed.patch}
```

Supply a standard repository-relative Git diff editing existing Python
modules under `backend/packages/harness/deerflow/`. The benchmark reads
local Git objects and applies each patch inside its own staged tree. Both
arms share the Gateway, extension API, evaluator, settings and dependencies.
The comparison requires different resulting module contents. It permits
matching assemblies. Each Trial must match its own planned assembly.

Plan records the tree, patch and host digests and the preview imports.
The host digest covers code only, as described under
[Versioned execution batches](#versioned-execution-batches).
Each Trial seals a separate `subject.json` with observed module locations,
content digests and unloaded targets. Loading a module cannot establish that
a particular branch ran. Grade checks the receipt offline. Keep the complete
directory private. The workers execute Python with local privileges. Review
all materials first. Hashes detect drift and do not sandbox untrusted code.

`settings_sha256` covers the written configuration and run context, before
secret expansion. The worker checks and normalizes only the pinned SQLite
and skills paths. Both previews must agree. The parent and Grade compare
each Trial with its own preview, independently of descriptor equality.

## Evidence for offline checks

A Python check can declare `requires: [model_requests.v1, conversation_state.v1]`.
Read observed requests with `ctx.evidence.get("model_requests.v1").require()`
and native conversation state with `ctx.state`. Existing events, runs and files
remain available. Use `request_budget` for boundary tests or `request_stability` for
comparisons across calls. Both labels use the same evidence contract. Provide matching
`evidence.json` in each validation example. Map the state ID to a JSON object
and each observed ID to an array of ObservationRecord objects in sequence
order, starting at 1. Use 32 zeroes for execution_id, the task ID, arm
`fixture` and rep 1. Fixtures exercise the check without starting a worker.
A check that reads the run journal maps `run_events.v1` to the example's
events in the same file. Without it the example is a clean delivery.

An experiment can also declare `evidence.required` and `evidence.optional`.
The runner resolves a single provider per capability before assembly.
Only runner-approved bindings can add plugins. The approval list defaults
to empty. Tests install a synthetic observer at the physical request
boundary. There is no production observer in this repository.
An unavailable optional view is reported as unobserved. Grade verifies
the seal and the observations manifest, including all record members.
Scripts using `position: ledger` also retain a sealed `script-progress.jsonl`
for diagnostics. Its token estimates are independent of provider billing.

The collector and the offline manifest reader both check the caller against
the plan. Each caller is `lead` or `subagent:<name>`. A plan requesting only
`lead` excludes subagent observations. Call records must also match the
selected observer's placement.
A request observed before a transformation cannot substitute for the
physical model request. If a sealed record contradicts the plan, Grade
marks that trial unscorable and keeps the remaining valid pairs.

### Running a scripted experiment with the test observer

From `backend/`, use the test adapter for Plan and Run. It approves the
fixture only for that invocation and refuses live execution. Grade and
Report use the ordinary offline entry point, without the fixture.

```sh
EXPERIMENT=compaction-observation
NEW_DIR=$(mktemp -d)
PYTHONPATH=.:tests uv run python -m support.agent_tasks_offline plan "$EXPERIMENT" --out "$NEW_DIR/preview"
PYTHONPATH=.:tests uv run python -m support.agent_tasks_offline run "$EXPERIMENT" --out "$NEW_DIR/run"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks grade "$NEW_DIR/run"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks report "$NEW_DIR/run"
```

Set `EXPERIMENT` to the experiment name and use a fresh private directory
for `NEW_DIR`. The preview has a different execution ID from Run.

### Context budget boundary

Run both experiments in order from `backend/` with the offline test adapter.
These examples test the exact-fit condition in [#9191](https://github.com/bytedance/deer-flow/pull/9191).
Both arms pin the date injected into the prompt to 2026-12-19. Control
restores the old `>=` refusal. Treatment keeps the checkout's `>` check.
Both use the same tool definitions, current counter and protected messages.

```sh
ROOT=$(mktemp -d)
PYTHONPATH=.:tests uv run python -m support.agent_tasks_offline pipeline context-budget-calibration --batch smoke --archive "$ROOT"
PYTHONPATH=.:tests uv run python -m support.agent_tasks_offline pipeline context-budget-boundary --batch smoke --archive "$ROOT"
```

The first lead request of turn two must include both turns during
calibration. Inspect the `fields` of the calibration check in both rows of
`grades/<grade-id>/grades.jsonl`. They must agree. The message budget is
the model window less the output reserve (1,024), system (2,247) and tool
schemas (5,289). The active message needs 27 tokens and history uses 760.

| Window | Available | Control history | Treatment history |
| ---: | ---: | ---: | ---: |
| 8,586 | 26 | 760 | 760 |
| 8,587 | 27 | 760 | 0 |
| 8,588 | 28 | 0 | 0 |

Check `scenario`, `current-kept`, `history` and `state-intact`. The
system and active message digests must match, retained history must match
the calibrated messages and the stored thread must keep both turns.
A failed `precondition: true` check marks that trial `eval_error` with
`scenario_missed` and excludes the pair. A genuine failure at a verified
level still counts. If inputs drift, review the change and save a new
calibration. Copy the agreed fields and the control execution ID, seal and
grader digest into each `budget-{below,exact,above}/hidden/calibration.json`.
Set `window` and the matching task's `context_window` to reserve + system
+ tools + protected, adjusted by −1, 0 or +1. Refresh the example requests
and rerun validation and all three levels. Keep the old archive for replay.
These estimates check the scripted requests and cannot establish billing.

### System prompt stability

`system-prompt-stability` compares a reverse patch for
[#9171](https://github.com/bytedance/deer-flow/pull/9171) with the unpatched
checkout. It covers a retried call after an ordinary tool result and the
first creation of a durable field. The check matches the target tool name
and invocation ID in thread state with a successful result and the ordered
call and receipt in a subsequent request. Repeated attempts cannot supply
an unrelated result. Both controls should fail only `system-stable` and
both treatments should pass. These are scripted protocol checks with tools
bound, without a real provider.

### Compaction observation

`compaction-observation` records a completed context compaction as evidence.
It registers a test fixture with the host's existing context-compaction
observer registry. It adds no hook and changes no Gateway code.

PR 8114 added an ACTIVE USER REQUIREMENTS section to the built-in summary
template. Both arms run the pinned harness. The control arm sets
`summarization.summary_prompt` to the template that PR 8114 replaced, copied
from langchain 1.3.14. The treatment arm sets null, which selects the built-in
template. A test compares both template hashes with the installed packages.

```sh
NEW_DIR=$(mktemp -d)
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline compaction-observation --batch smoke --archive "$NEW_DIR"
```

The adapter approves the request fixture and the compaction fixture for its
invocation. The ordinary entry point approves no observer and refuses the
experiment at Plan with `context_compaction.v1: no_provider`. Grade and
Report of a finished run work through the ordinary entry point.

Both tasks send the same three synthetic turns, and the scripted model
answers the summarizer with one fixed synthetic summary in both arms.
`compaction-single` reaches a five-message threshold in the third turn, so
the host compacts the first two turns once. `compaction-none` has a threshold
of 100 and never compacts.

A `context_compaction.v1` record identifies a host event by run, turn,
thread and host task. It holds content hashes and counts, and no text. The
checks of `compaction-single` compare these items with the task's own turns:

| Item | Compared with |
| --- | --- |
| Source hashes, in order | The four messages of the first two turns |
| Turn, caller, kept count | The third turn, the lead agent, two messages |
| Output hash | The scripted summary and `summary_text` of the stored state |
| Stored messages | The current request once, and no compacted message |
| Summarizer call | One call in the same run, whose receipt names the same output |

The scripted model writes a receipt on the summarizer's response in the run
journal. It counts the markers that the task's script names, in the
instructions before the conversation. `## ACTIVE USER REQUIREMENTS` counts 0
in the control arm and 1 in the treatment arm. The count is the reported
field `template_markers.active_user_requirements`. A missing or malformed
count invalidates the trial. The task checks the receipt without knowing its
arm. The CI policy verifies the expected contrast in the report. Each arm's
assembly also records its `summary_prompt_hash`.

To test another template, copy the experiment to a private YAML file.
Set control's `summary_prompt` to `null` for the built-in template and
treatment's to `"Summarize the following conversation: {messages}"`.
Keep both tasks. The expected counts now reverse to 1 and 0. The first
user turn quotes the heading in the conversation, so counting the whole
request would produce a false match. With `trials: 2`, look for four valid
pairs and the same counts when the arms run in the opposite order.
Apply those expectations to your own report. The repository smoke policy
keeps the original direction and one repetition.

Marker counts cover the instruction prefix up to the first opening
`<messages>`, `<existing_summary>` or `<new_messages>` tag followed by a
newline. The middleware supplies the latter two boundaries when the template
inserts `{messages}` directly. Reserve these tags for history and place the
markers being measured before it. An unrecognized boundary leaves the counts
unavailable, which excludes the pair when a probe requires them.

Whether the threshold fires does not depend on the arm. A trial with another
number of compactions than its task is built for missed the scenario. Every
check raises for it, so the trial is an evaluation error and stays out of
both pass rates.

#### Zero events and lost events

The host dispatches the event without waiting for the observer. An observer
that received nothing therefore proves nothing: the dispatch can be late,
lost or cancelled while the trial ends cleanly. The collector calls the
evidence complete only when all of these hold:

- the fixture was registered once in the served Gateway application;
- the collector closed after the Gateway shut down, so no callback can still
  arrive. The Gateway's wait for pending callbacks is bounded and reports no
  outcome, so the shutdown alone confirms nothing;
- the record count agrees with two sources apart from the observer: the
  `summary_result` entries of the run journal, and `summary_text` of the
  stored state;
- each record's source hashes are, in order, contents of messages that the
  run journal holds before that pass, or of its own run's requests. A journal
  message is named once at most, and never while the stored state still holds
  it.

The manifest entry then holds the count as `expected` and the sources as
`basis`. Grade derives the count, the run and the compacted count of each
pass, the source hashes and the last output hash again from the sealed
`events.jsonl` and `state.json`. It binds each record to the trial's runs and
thread by the host's ids and checks its caller against the planned scope.
A missing or malformed message list cannot establish what the state kept.
A malformed event or a scope mismatch invalidates this trial alone. The
remaining pairs still produce a report. Content hashes never attribute a record.

The worker has further reasons for a partial entry that Grade does not derive
again: a run that did not end successfully, a summarizer call that failed, a
receipt that disagrees with its response, and a trial that did not complete
its turns. A manifest that is edited from partial to complete and sealed
again can overstate these.

| State | Manifest and report | Checks |
| --- | --- | --- |
| Not selected | No entry; the plan gives the reason | Not requested |
| Events confirmed | `complete`, `expected` equals the records | Scored |
| Zero confirmed | `complete`, `expected: 0`; `no_events_confirmed` | Scored |
| Missing | `missing` with the reason; `unobserved` | Unscored |
| Partial | `partial` with the reason; the count is unconfirmed | Unscored |
| Failed verification | The trial is `unverified` | Unscored |

An unscored trial is an evaluation error. It stays out of both pass rates.
A report names a zero of events as zero compaction events and never as zero
model calls. A coverage row gets a `reason` only when it has one, so a report
of older evidence without a gap is unchanged. An older trial whose request
evidence was partial, missing or not selected regrades with the reason added
to its error text, and a partial entry gets the flag `partial_evidence` in
place of `unobserved`. Its verdict, the pass rates and every digest stay the
same. A partial row of event evidence shows its record count next to the
expected count.

#### Limits

- The example shows that a compaction can be observed and that each arm's
  template reached the summarizer. Both arms receive the same fixed summary,
  so it says nothing about how well a real model keeps a user's requirements.
- The run journal entry is best-effort telemetry of the host. When the host
  cannot write it, the count stays unconfirmed and the entry is partial.
- A callback that arrives after the collector closed is refused. It leaves a
  warning in the worker's log and no record. A callback that the Gateway cuts
  off at shutdown never resumes. Only the Gateway's drain timeout in
  `gateway.log` shows it, and the count check makes the entry partial.
- The fixture records compactions of the lead agent. An event of another
  task is noted as a gap, so that trial's evidence is partial.
- Completeness needs a completed scripted run with one scripted model for the
  lead and the summarizer. A run that failed, a summarizer call that failed
  or was abandoned, and a receipt that disagrees with its response leave the
  evidence partial.
- The kept count and the transform fields have no second source. They are
  the host's report through the observer, and only the task's check compares
  them with its expectation.
- The source check confirms that each source is a message the conversation
  lost. It cannot say which pass removed a message when a trial has several
  compactions, or when something else removed messages too.
- A source that the journal does not hold with the same content cannot be
  confirmed and leaves the entry partial. An injected reminder is one, and so
  is a user message that carried uploads: the state holds it with a preamble
  and the journal holds the original text. No committed task has such a turn.
  The entry is also partial when the stored state holds another message with
  the content of a removed one and the journal never recorded that message.
- With several compactions in one trial, only the last output hash has a
  second source.
- Redaction that changes `summary_text` or a journal entry breaks the
  reconciliation, and the trial fails verification. Synthetic input holds
  nothing to redact.
- The seal and the manifest are digests without a signature. They detect an
  accident and an inconsistent edit. They do not detect an editor who rewrites
  the journal, the state, the records, the manifest and the seal together.

## Read a result and use it in CI

Start with the exact `reports/<report-id>/report.md`. The first table links
each accepted grade to its own trial, indicates whether the pair counts,
and lists failed checks and selected observations. It also links the exact
grade version. Read the exclusions before interpreting the paired rates.
Each run needs a single terminal event matching its recorded status and a
single delivery receipt.
A missing or duplicate receipt excludes the pair. One receipt listing no
files counts as an observed failure for a required delivery.
For a configuration change, scalar numbers, booleans and null are shown.
Strings and objects are hidden. The assembly paths show what changed during
setup. They cannot tell you whether the target behavior ran.

A task author can opt in to reporting numeric or boolean observations.
For example, the `summary-request` check declares
`report_fields: [summary_calls, template_markers.active_user_requirements]`.
Each path starts at that check's `fields`. Grade freezes the selection with
the check result. Report uses `trial_checks[].facts` with keys such as
`summary-request.template_markers.active_user_requirements`. Missing or
non-numeric, non-boolean values appear as null (`n/a`). Review the field
names and values for sensitive data before including them. Earlier grades
without a selection still produce a report.

The [benchmark workflow](../../.github/workflows/backend-benchmark-tests.yml)
runs a separate no-provider job on non-draft PRs and pushes matching its
branches and paths. These include the benchmark, test infrastructure and
five middleware files exercised here. Use **Run workflow** for other paths.
Run the same job locally from a clean checkout in `backend/` after installing
the development dependencies.

```sh
CI_ARCHIVE=$(mktemp -d)
PYTHONPATH=.:tests uv run --no-sync python -m support.agent_tasks_ci --archive "$CI_ARCHIVE" --expected-head "$(git rev-parse HEAD)"
```

The [repository policy](../tests/support/agent_tasks_ci.py) calls the real
`pipeline --batch smoke --json` twice. It expects one fully scored delivery
pair and two compaction pairs, complete usage, all scripted outcomes passing,
a confirmed zero in the negative control and template counts of 0 and 1.
It checks the report event's pair counts against the saved report and
requires the aggregate rates and delta to agree with the all-pass rows.
Each command's exit code describes stage completion. A successful Grade
can still leave zero valid pairs. The policy exits nonzero on incomplete
coverage, an unexpected revision, local changes, mismatched digests, missing
observations or unexpected outcomes. Those expectations belong to these two
examples. A source regression with a deliberately failing control needs its
own policy.

For a custom job, keep the JSON document from this invocation. Read the
`report` event's `id`, check the run, execution, evidence, grade and report
identities, and verify the tested commit against the checkout SHA. Use
`archive.run` for the directory under `runs/`. The independent
`execution_id` identifies the evidence. The archive index can select a
later regrade. Inspect `paired.planned_pairs`, `pairs`, `cost_pairs`,
`excluded_pairs`, the per-task results and any required facts before applying
your threshold. With no valid pairs the delta is null.

The job publishes only a short JSON summary. Keep the archive, raw reports,
grades, prompts, stdout from live tools, logs and local paths private.
Use a read-only checkout token without persisted credentials and a separate
trusted job for any opt-in paid execution. Candidate code and Python checks
execute on the runner.

## Versioned execution batches

Choose a private archive directory outside the checkout. From `backend/`,
the following command validates the selected tasks, freezes one plan, runs
it once, grades the recorded trials and publishes a report.

```sh
ARCHIVE=$(mktemp -d)
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks pipeline smoke --batch smoke --archive "$ARCHIVE" --json
```

Each invocation creates a new design and execution. Choose `smoke`, `pilot`
or `formal` explicitly. They have independent inputs, run IDs and reports.
Batch names describe intent. They do not change the selected task IDs,
repetition count or model. A provider run still requires explicit `--live`
for that invocation. Use the test adapter with `pipeline` for the scripted
observer cases. It always refuses live execution.

To review a plan before starting its workers, run the stages separately.
The example extracts the design and grade IDs from this invocation's JSON.
Inspect the frozen `experiment.json` before executing the Run line.

```sh
WORK=$(mktemp -d)
ARCHIVE="$WORK/archive"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks plan smoke --batch pilot --archive "$ARCHIVE" --json > "$WORK/plan.json"
DESIGN_ID=$(uv run python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["design"])' < "$WORK/plan.json")
printf '%s\n' "$ARCHIVE/designs/$DESIGN_ID/experiment.json"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks run smoke --from-plan "$ARCHIVE/designs/$DESIGN_ID"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks grade "$ARCHIVE/runs/$DESIGN_ID" --archive "$ARCHIVE" --json > "$WORK/grade.json"
GRADE_ID=$(uv run python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["grade"])' < "$WORK/grade.json")
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks report "$ARCHIVE/runs/$DESIGN_ID" --archive "$ARCHIVE" --grade-id "$GRADE_ID"
```

Write redirected output outside a new archive. The shell creates that file
before the command runs, and a new archive must start empty.

Without `--json`, each archive command shows the same progress on stderr and the same
summary on stdout as its ordinary form, with the paths of the archive. A
frozen design is not assembled again: `run --from-plan` starts at the
frozen plan and shows its setting, assembly difference and environment
from the frozen record. After the summaries the command prints `Archive
flow`: one line per stage, with the flow state (planned, recorded,
completed, not started, usage coverage) apart from the task outcome
(passed, failed, unscored, valid pairs), then the paths of the design, the
evidence, the grade and the report, and one next step that the archive
accepts. A report line names the Grade it was built from. Without a valid
pair the output says that the arms' pass rates are not compared.

`--json` prints the ordinary JSON document of each command, or
`{"archive": ROOT, "events": [...]}` with `--archive`, `--from-plan` and
`pipeline`, as one document without human progress. Through a pipe the
output has no control sequence.

`grade --archive` and `report --archive` always append a new version, also
with `--verbose` and `--markdown`. `--markdown` prints the report that this
call published. To read an existing version without writing one, open
`ROOT/grades/ID/grades.jsonl` or `ROOT/reports/ID/report.md`. An ordinary
`grade` or `report` of `ROOT/runs/ID` is refused. It names the archive form
and every Grade of that run with its report command, and it never picks one.
A suggested grade command keeps the `--tasks` override of the call it
continues. When the override itself is the fault, the output says so and
offers no grade without it. A run that recorded no trial is never offered a
grade: it leads to a new design. When a validate or plan stage keeps only an
error class, the output names the ordinary preview `plan EXP`, which prints
the refusal and writes nothing.

A frozen design owns the execution ID in its experiment record. Its Run
directory uses the design ID for the one-time claim. Run checks the original
definition, staged materials, current tasks and scripts, observer identity,
code and installed versions before execution. Drift requires a new plan.
A second invocation cannot resume or replace a consumed design.

The code check covers the Harness, the installed versions and the host in
three parts: the Gateway, the extension API and the runner. The runner part
is every file in `cli/`, `core/` and `runtime/` except bytecode, and the
top-level `*.py` files of the benchmark. Every file there counts, also one
that an editor or the Finder wrote (`.DS_Store`), and such a file refuses
the run as `code.host.runner drift`. The plan separately binds the selected
tasks, experiment, profile and scripts. Unused data and documentation can
change without invalidating the plan. A refused run names what drifted in the event's `drift` list and in
its reason, for example `code.host.runner drift` or `environment drift`.
The names are `definition`, `code.host.gateway`, `code.host.extension_api`,
`code.host.runner`, `code.harness`, `code.dependencies`, `definition or
selection`, `environment`, `script`, `observer`, `turn schedule`, `task or
evaluator` and `source`. A plan frozen by a version without host parts is
refused as `code.host.runner drift`. Other failures record the exception
class only. A validation error adds its field paths and error types. A path
part is shown only when it is a list index or a field name that the
benchmark's own models declare; every other part, such as a mapping key or an
unknown key, is shown as `*`, and values and messages are never recorded.

The checks run in this order. Run compares the definition hash and the
code parts before it parses the experiment or a task, so an edited
definition that no longer parses, selects an unknown task or is gone is
`definition drift`. A selected task that no longer loads is `task or
evaluator drift`. A profile file that changed or no longer loads is then
`environment drift`. Each task is then compared with the plan: an edited
task is `turn schedule drift` or `task or evaluator drift`, before the
checks that read the task and before any environment preflight.

Run Grade again with the same explicit Run path to create a new version.
Use `--tasks DIR` for a reviewed grader correction. The archive retains
that grader separately. The new Report must name the resulting Grade.
`index.json` and `index.md` select the most recent successful report per
Run and retain earlier event references. Keep additional analysis in
`analysis/` and human findings in `conclusions/`.

Each stage records its command with private paths replaced, UTC times,
status, exit code and summary streams under `events/`. Skipped stages
have a reason and no process exit code. An interrupted or partly executed
batch retains its trials, and the flow says how many were recorded. Grade
the recorded trials as a new version (`grade ROOT/runs/ID --archive ROOT`).
To run the missing trials, freeze a new design: a design runs once, and the
output never recommends running a consumed design again. After drift,
freeze a new design from the current files. Four harness failures are
recorded with a fixed reason and shown with a place to look: `environment
cleanup unconfirmed` after a trial, `environment probe cleanup unconfirmed`
after a preflight that ran no trial, `missing capability` and `environment
preflight failed`. A validation error of an ordinary command shows the
field paths and error types of an invalid definition, and a YAML fault
shows its line. Neither shows a value or a key that the author wrote: a
number counts as a position only below a declared list.

A trial that started and left no record counts as started, with or without
a display: the run event's `not_started` holds only the trials that never
began. When the reader of stdout or stderr goes away, as in
`pipeline ... | head`, the output ends there. Every stage is still recorded
and the exit status is that of the stages.

An ordinary directory that merely has the shape `DIR/runs/ID` beside some
`index.json` is not an archived run. Only an index that names the design
redirects `grade` and `report` to their archive form. Evidence that a batch
froze stays refused by the ordinary commands when its index is gone or
damaged, and no command is offered. Where the run has no `grades.jsonl`,
`report` says that the index must be restored first. The same ordinary
`report`, repeated after that, lists what the restored history allows and
writes nothing. The archive admits one writer. Keep it local and trusted. Digest
checks detect drift and provide no protection against an operator replacing
the entire archive. The original flat commands continue to use their
original output layout.

### Regrade without another execution

Continue in the shell that ran the staged `pilot` example above. The directory
given to `--tasks` contains a folder for each selected task. Review any
replacement checks and Python code before using them. This example starts
with an unchanged copy, so both arms should still pass.

```sh
REVIEW=$(mktemp -d)
cp -R scripts/benchmark/agent_tasks/tasks/deliver-csv-summary "$REVIEW/"
RUN="$ARCHIVE/runs/$DESIGN_ID"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$RUN" --tasks "$REVIEW" --archive "$ARCHIVE" --json > "$WORK/regrade.json"
NEW_GRADE_ID=$(uv run --offline python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["grade"])' < "$WORK/regrade.json")
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$RUN" --archive "$ARCHIVE" --grade-id "$NEW_GRADE_ID" --json > "$WORK/reported.json"
uv run --offline python - "$WORK" <<'PY'
import json, sys
from pathlib import Path
work = Path(sys.argv[1])
old, new, report = [json.loads((work / name).read_text())["events"][-1]
                    for name in ("grade.json", "regrade.json", "reported.json")]
assert old["grade"] != new["grade"] == report["grade"]
assert old["evidence_sha256"] == new["evidence_sha256"] == report["evidence_sha256"]
print(work / "archive" / "reports" / report["id"] / "report.md")
PY
```

For an actual correction, update only the grading rules in the review copy
and repeat Grade and Report. A changed grader digest adds `grader_changed`
to the grade. Changing a prompt, upload or budget changes the input. It
requires a fresh experiment and makes the old trial ineligible for that
replacement task (`task_changed`). Keep the old report ID for comparisons.

## Per-turn uploads and snapshots

A task can mix plain messages and structured turns. Keep files needed from the
start under `seed/uploads/`. Put later files directly in `materials/` beside
`task.yaml`. Give each upload a unique basename across seeds and turns.

```yaml
turns:
  - text: Draft a note from the first source.
    uploads: [first.txt]
    snapshots: [uploads/first.txt, outputs/note.txt]
  - Review the draft.
  - text: Integrate the update and present the note.
    uploads: [update.txt]
    snapshots: [outputs/note.txt]
```

The plan pins the turn order, file bytes and requested snapshot paths. Only
declared materials enter the staged input. The worker checks the Gateway's
stored bytes before each run and waits for the preceding run's terminal event.
An abnormal stop ends the sequence. Relative snapshot paths start with
`uploads/`, `workspace/` or `outputs/`. Links, hidden components, parent
references and absolute paths are refused.

Each structured trial keeps a sealed `turns.json`. Its rows link the run ID to
new uploads, the actual visible upload inventory before that run, terminal
snapshot digests and the paths missing at capture time. Inspect the bytes
under `snapshots/<turn>/` with turn numbers starting at 1. A missing draft is
recorded in `missing`. Removing a captured draft later breaks verification.
The final delivery check still reads the final thread data and delivery event.

Reproduce the two-turn visibility and six-turn editing comparisons offline
with `uv run python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'turn_materials or turn_schedule'`.
The tests save `editing-diagnostics.json` in each test's temporary directory
beside the original bundle. Compare the blind write block, actual read-back,
retried arguments, retry block and number of duplicate final lines separately.
The scripted agent retries in both arms. These trials measure the gate under
a fixed recovery sequence and cannot estimate how often a live model recovers.
