# Background skill review example

An opt-in Python extension for [#2437](https://github.com/bytedance/deer-flow/issues/2437).
A lead-agent run can use many tool-call rounds. After such a run, a background
reviewer reads the sealed run evidence. It drafts one revision of a custom skill
that the run used. The extension stages the draft through the host `SkillMutationService`.
The skill owner applies, discards or later reverts it. Nothing publishes
without the owner.

The package uses extension API 0.2.13 and changes no host code. The host owns
evidence, model access, skill storage, the security check and revision history.
This package owns the trigger and the draft policy.

## How it works

```
lead run ──> ToolRoundMiddleware        count tool-call rounds per thread
run ends ──> on_task_stop               threshold reached and status success?
          ──> background worker         wait for the sealed snapshot
                                         find the custom skills the run used
                                         one model_invoker call drafts a revision
                                         check the draft, then stage() it
owner    ──> GET  /candidates/{id}      diff of SKILL.md
          ──> POST /candidates/{id}/apply    host check(), then commit(assessment_ref)
          ──> POST /candidates/{id}/revert   append-only rollback
```

### When a review starts

- `ToolRoundMiddleware` sits at `Placement.MODEL_LOGICAL` on the lead agent.
  It counts one round for each logical model decision that requests tools. A
  parallel tool batch is one round. A host retry of the provider call does not
  count again.
- A direct `skill_manage` call resets the thread count. The agent maintained
  its skills itself, so a review would only second-guess that edit.
- The middleware never starts a review. The host stages a revision only against
  sealed evidence, and the evidence is sealed after the run ends. So the review
  starts from `on_task_stop`, when the run completed with status `success` and
  its thread reached `threshold`. The count then starts over.
- A failed, aborted or paused run keeps the count. A later successful run in the
  same thread can reach the threshold.
- One worker on the service event loop runs the reviews one at a time. A queue
  holds at most `max_queue` runs. A run is reviewed at most once.

### What the reviewer drafts

1. It waits for the sealed snapshot. A `pending` snapshot is read again after a
   short delay. A `partial` snapshot, or one that stays `pending`, ends the
   review with `SOURCE_UNSEALED`.
2. It finds the custom skills that the run used. The host does not record skill
   observations yet (`CompletedRunSnapshot.skill_observations` is empty), so the
   reviewer scans tool-call arguments for `/skills/custom/<name>/` paths. The
   host authorizes each name again in `read_skill` against the operator's
   `target_skills` grant.
3. It takes the first skill that is enabled, owned by the run owner, outside its
   cooldown, and without a pending candidate.
4. It makes one `model_invoker` call with a JSON schema. The system message is
   fixed text from this package. The skill body and the run transcript travel
   in the user message as data.
5. It accepts the draft only when all of these are true:
   - The decision is `revise`, and the content differs from the current skill.
   - The size is within the host `max_main_bytes`.
   - The draft cites at least one transcript `seq`, and every cited `seq` is a
     line that the reviewer sent.
6. It stages the draft with the idempotency key `skill-review:<run_id>:<skill>`.
   The live skill does not change. The extension does not parse the front
   matter. `stage` enforces the host rule (only the body and `description` can
   change) with the host YAML parser. A draft that the host refuses for its
   content ends as `STAGE_FRONTMATTER_CHANGED`, `STAGE_INVALID_FRONTMATTER` or
   `STAGE_QUOTA_EXCEEDED`.

### Against self-reinforcement

A reviewer that edits a skill and then reviews runs that follow its own edit can
strengthen its own mistakes. The example uses five guards:

| Guard | Effect |
| --- | --- |
| Host-direct model call | `model_invoker` does not enter the lead middleware chain, so the reviewer cannot count rounds or trigger a review of its own work. |
| Owner approval | The extension only stages. A person applies the candidate. |
| One pending candidate per skill | While a candidate waits, the skill is not reviewed again (`PENDING_CANDIDATE`). The slot is free only when the host shows that the proposal is gone, terminal or expired. A transient host answer such as `BUSY` keeps the slot (`PENDING_UNCONFIRMED`). An accepted commit keeps the slot until the host finishes or aborts it (`PUBLISHING`). |
| Cooldown | When the host reports a reviewer draft as `APPLIED`, the next `cooldown_runs` qualifying runs of that skill are not reviewed (`COOLDOWN`). Those runs mostly show the effect of the reviewer's own edit. The service reads the commit outcome before it judges a run, so a lost `apply` response or a `PREPARED` commit that recovery finishes later also starts the cooldown. |
| Grounded drafts | A draft that cites no transcript line, or a line that does not exist, is dropped (`NO_EVIDENCE`, `UNKNOWN_EVIDENCE`). |

### Publication and rollback

`apply` runs the host `check` first. Only an `allow` decision continues to
`commit`. The commit carries an `AssessmentRef` whose `report_id` is the SHA-256
of the review record: source run, snapshot, evidence revision, base revision,
cited `seq` values and rationale. `revert` appends a new host operation, so the
history stays append-only.

The candidate state follows the publication state of the host operation, not
the request:

| Host publication | After `apply` | After `revert` |
| --- | --- | --- |
| `APPLIED`, `NO_CHANGE` | `applied` | `reverted` |
| `PREPARED`, `NEEDS_REPAIR` | `publishing`, operation id kept | `reverting`, operation id kept |
| `ABORTED` | `aborted` (the proposal cannot commit again) | stays `applied`, so a rollback is still available |

A retry never acts twice. `apply` reads the owner-bound proposal first. When
the host already recorded a commit, for example after a lost response or a
cancellation after admission, `apply` returns that operation. A retry of a
`reverting` or `reverted` candidate reads the recorded revert operation. After
an `ABORTED` revert, the next attempt uses a new default idempotency key,
because the host returns the recorded `ABORTED` operation for the old key.

## Install and configure

From the DeerFlow checkout root:

```sh
make extension-install SOURCE=examples/deerflow-extension-skill-review
```

The extension needs three operator grants in `config.yaml`. A restart is
required. The skill mutation prerequisites apply: a durable database backend,
`run_events.backend: db`, and a single POSIX host with local disk.

```yaml
plugins:
  - name: skill-review
    package: deerflow-extension-skill-review
    use: deerflow_extension_skill_review:install
    enabled: true
    host_access:
      evidence:
        owners: ["your-user-id"]
      model_invocation:
        roles:
          default: your-configured-model
        max_concurrency: 1
        timeout_seconds: 120
      skill_mutations:
        owners: ["your-user-id"]          # subset of evidence.owners
        operations: [stage, check, commit, revert]   # discard is part of stage
        trigger_agents: [lead_agent]
        target_skills: [example-skill]    # skills the reviewer may revise
        topology: single_host_local
    config:
      threshold: 10            # tool-call rounds per thread before a review
      cooldown_runs: 3         # qualifying runs skipped after an applied draft
      model_role: null         # model_invocation role; null selects default
      max_events: 400          # evidence events read per review (1-2000)
      max_transcript_chars: 60000
      max_queue: 8
      timeout_seconds: null    # shorter than the host timeout, if set
```

Without one of the grants the service fails to start with a `NOT_GRANTED`
diagnostic. The middleware still counts, but no review runs. An unknown or
mistyped `config` key fails the install.

## HTTP surface

All routes are under `/api/extension-skill-review`. Every route except `/health`
resolves the host principal. A caller sees and acts on their own candidates
only. Another owner's candidate reads as 404.

| Route | Purpose |
| --- | --- |
| `GET /health` | readiness and threshold |
| `GET /candidates` | the caller's candidates |
| `GET /candidates/{id}` | one candidate, with the `SKILL.md` diff while it is pending |
| `POST /candidates/{id}/apply` | host `check`, then `commit` with the review attached |
| `POST /candidates/{id}/discard` | discard a pending candidate |
| `POST /candidates/{id}/revert` | roll back an applied candidate |

## Offline tests

The tests use a fake host that implements only the public contract and a
scripted model. They need no Gateway, model or network:

```sh
cd examples/deerflow-extension-skill-review
uv run --no-project --python 3.12 --with pytest --with pytest-asyncio --with httpx \
    --with ../../backend/packages/extension-api \
    --with-editable . python -m pytest tests/ -q
```

`tests/test_review.py` drives a lead run through the real middleware and
lifecycle contributions. The run has 10 tool rounds. It produces one review and
one staged candidate. The test then applies the candidate and reverts it to the
original bytes. The same file covers these refusal paths:

- unsealed evidence
- no custom skill used
- a skill outside the grant
- ungrounded or invalid drafts
- a model failure
- a pending candidate and the cooldown
- a denied host check
- a full queue
- `stop()` during a review
- a `BUSY` host while a candidate is pending
- `ABORTED` and `PREPARED` reverts
- an `apply` retry, and an `apply` cancelled after host admission
- a front-matter line with a YAML comment

## Scope and host gaps

- **This is an example.** Candidates live in process memory. After a restart,
  pending host proposals stay until the host TTL expires them, but this
  extension no longer lists them.
- **One process.** The round counts are in memory. The host skill mutation
  capability is single-host, so a multi-process Gateway is out of scope.
- **Revisions only.** `SkillMutationService` revises existing skills. The
  extension cannot create a new skill from a conversation. That half of #2437
  needs a host `create` operation.
- **Skill detection is a heuristic.** A host-recorded skill observation in the
  completed-run snapshot would make it exact. The extension already reads
  `skill_observations` first.
- **No quality claim.** The checks are structural: grounding, size and name. The
  owner decides whether a draft is better. For regression-gated publication,
  submit the candidate text to the
  [skill-evolution example](../deerflow-extension-skill-evolution/README.md).
- [#7575](https://github.com/bytedance/deer-flow/pull/7575) proposes a broader
  self-evolution extension with its own UI and versioning. This example adds
  only the trigger and the draft, and uses the merged host contract for the
  rest.
