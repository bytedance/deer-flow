# Architecture

[All guides](../../README.md) · [简体中文](../cn/arch.md)

**Goal for v0.1** — A contributor can express one change, run matched tasks through the local DeerFlow Gateway, show the behavior that actually changed and publish a reproducible comparison for review and CI. An evaluator can correct the rubric later using the same evidence.

## What a comparison has to prove

| Question | Evidence to require | Common mistake |
| --- | --- | --- |
| What was changed? | Declared intervention and resolved differences against a shared baseline | Trusting an experiment name or a patch filename |
| What loaded? | Host identity, prepared arm, actual assembly and applicable source or environment receipt | Treating a plan preview as runtime proof |
| Was the relevant behavior exercised? | Trigger conditions, a matching call, ordered events or confirmed absence, and a neighboring control case | Inferring a branch from a module import or an empty event list |
| What effect was measured? | Same checks, paired outcomes, exclusions, usage coverage and selected observations | Comparing raw arm totals or extrapolating scripted answers to live quality |

For example, the [budget experiment](middleware.md) can hold both assembly descriptions fixed while editing a comparison operator. One arm keeps 760 history tokens at an exact fit and the other keeps none. The preserved current message and stored thread are separate checks. In [compaction](compaction.md) the pass rates agree, yet the request receipt shows a changed instruction.

## Four contracts

```mermaid
flowchart TD
    D["Experiment, tasks and shared conditions"] --> P["Plan prepares both arms and checks differences"]
    P --> F["Frozen plan and materials"]
    F --> A["Control worker and Gateway"]
    F --> B["Treatment worker and Gateway"]
    A --> E["Seal evidence per trial"]
    B --> E
    E --> G["Grade verifies and scores offline"]
    F --> G
    G --> R["Report pairs by task and repetition"]
    R --> M["Markdown for review"]
    R --> J["JSON for CI decisions"]
    Q["Revised checks"] -.-> G
```

The two worker paths show isolation. The runner currently schedules trials **sequentially**. For each repetition it follows task order and runs each pair back to back, alternating the leading arm between repetitions. Only Run calls a model. Plan can still import trusted code, assemble a Gateway and preflight an environment.

| Contract | Owner and minimum information | Consumer |
| --- | --- | --- |
| Experiment definition | [spec](../../core/spec.py) and [tasks](tasks.md) define the subject, intervention, common conditions, tasks, checks and requested evidence | Plan validates the question and prepares inputs |
| Execution plan | [plan](../../core/plan.py) freezes the execution ID, trial order, input and grader digests, policy, material identities, previews and observation scope | Run verifies prerequisites, Grade and Report know what was planned |
| Evidence bundle | [runtime](../../runtime/) records actual execution and observations under the [bundle schema](../../core/bundle.py). The parent seals the files for one trial | Grade checks identity and completeness offline |
| Evaluation result | [grade](../../core/grade.py) records triage, checks, metrics and grader identity. [report](../../core/report.py) pairs verified rows and links versions | Reviewers and [CI](ci.md) decide what is acceptable |

One trial is identified by execution, task, arm and repetition. Each user turn creates a Gateway Run within the trial thread. A run ID from the Gateway, the trial's execution ID and the archive's design directory ID serve different joins. [Archive layout](archive.md) shows where they are stored.

## Keep the independent variable explicit

| Kind | Fixed conditions | Required contrast |
| --- | --- | --- |
| [Configuration or context](experiments.md) | Implementation, task, other settings and host | One declared leaf differs after resolution and each task's assemblies differ |
| [Harness source](middleware.md) | One baseline, Gateway, dependencies, evaluator and settings | Resulting bytes differ in approved Python modules. Assembly descriptors may agree |
| [Public Skill](skills.md) | Metadata, supporting files, implementation and inputs | One `SKILL.md` body changes. Only the Skill catalog hash may change in the descriptor |
| Fixed Skill catalog | Pinned public Skill directories shared by both arms | Catalog names, revisions and installed bytes match. The declared non-Skill lever remains the only intended difference |

Every trial must match its own arm's preview. Every pair needs a common rubric and a measured scenario. The test author selects [evidence](evidence.md) ahead of time and states which facts are required. The experiment sets the expected direction. A check should not decide how to grade based on the arm.

### Prepare once, verify later

1. [The local registry](../../core/interventions/registry.py) resolves the intervention. Its [planning protocol](../../core/interventions/base.py) defines `validate`, `apply`, `describe` and `verify`. Apply prepares both arms once. Describe reports the actual differences before preview. A later Run verifies the frozen inputs without applying patches again.
2. [PreparedArm](../../core/materials/prepared.py) binds checked settings and materials. Preview and execution share installation before Gateway startup. `FrozenMaterials` reconstructs bindings from `subjects`, `previews` and `materials`. Workers use contracts and material handlers.
3. [Comparison rules](../../core/comparison.py) dispatch to the local `rules.py` for the recorded kind and version. Only planning and pre-run verification load the corresponding `intervention.py`. Offline grade and report can interpret records without importing planning strategies.

### Freeze the comparison policy

Comparison format 2 requires `comparison.policy`. The public Skill policy looks like this.

```json
{
  "policy_version": 1,
  "distinct_assembly": true,
  "descriptor_paths": ["effective_policies.skill_catalog_hash"]
}
```

`policy_version` selects a trusted validator. `distinct_assembly` controls whether matching fingerprints invalidate a pair. `descriptor_paths` is an exact list of differences. `null` leaves paths unrestricted. `[]` requires no differences. Each task's preview is checked before saving. A missing policy, unknown version or disagreement with the registered policy is rejected. Archives cannot register code.

An experiment with `controls.skills` uses the same registered configuration or source policy while `FrozenMaterials` additionally validates every pinned catalog entry and the runtime `enabled_skills` list. `skill_content` keeps its existing policy and remains a separate two-revision comparison.

Comparison format 1 omits the policy and always uses version 1 for its kind. Earlier configuration records without a comparison retain their original pairing checks. Keep old validators when adding a policy. Reading or regrading an old run leaves its plan and seals intact. **Executing** an old frozen design still requires its pinned code and materials.

## Keep execution and evaluation separate

- Plan records independent digests for what the agent receives and how its result is checked. The first covers the scenario, turns, uploads and budget. The second covers checks, `probe.py` and hidden references. Scripts have their own hashes. A frozen plan stages the selected files.
- [Run](../../core/run.py) checks staged inputs before each trial. A fresh process, home, configuration, database and thread isolate the arms. [The Gateway driver](../../runtime/gateway.py) sends turns and collects receipts. Optional [Docker](environments.md) resources must be verified and reclaimed.
- Grade consumes sealed files. It uses one private copy of each task across both arms, compiles its probe from source and rechecks inputs after grading. [Regrading](archive.md) can replace the rubric while preserving inputs.
- Report verifies the plan and referenced evidence again. It uses one eligible set for quality and a narrower set when usage is incomplete. [The report guide](reports.md) explains both denominators. The CI policy owns thresholds and expected directions.

## Where to make a change

| Need | Start here |
| --- | --- |
| A new scenario for a PR | A [standalone directory](tasks.md) with its own definition, tasks and model scripts |
| A metric from existing evidence | A task probe or [offline checks](../../core/checks.py) and [metrics](../../core/metrics.py) |
| A new observable fact | [Evidence contracts](../../core/evidence/) and a reviewed observer. Prefer the public extension API for production |
| A new way to vary inputs | [Interventions](../../core/interventions/), [material handlers](../../core/materials/) and a preserved reader for each policy version |
| A new turn action or sandbox | [Turn contracts](../../core/turns.py), [runtime](../../runtime/) and [environment adapters](../../runtime/environments/) with receipt and isolation tests |
| A new display | [CLI presentation](../../cli/presentation/). Derive it from structured results and keep grading independent of the terminal |

The [CLI](../../cli/) owns argument parsing, output streams, progress sampling and rendering. [Core](../../core/) owns contracts, scheduling and offline decisions. Plan and Run are the runtime entry points. Workers avoid importing orchestration and terminal code. Top-level `trial.py`, `scripted_model.py`, `bundle.py` and `checks.py` preserve existing launch, YAML and staged probe imports.

v0.1 covers two arms on a trusted local runner. It does not supply a scheduling service, arbitrary cross-repository execution, multi-arm statistics, a significance test or a production observer package. See [release checks](acceptance.md) for what is covered and [module instructions](../../AGENTS.md) for development.

---

[Design an A/B test](experiments.md) · [Evidence and observers](evidence.md) · [Regression matrix](regression.md)
