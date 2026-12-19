# Compaction

[All guides](../../README.md) · [简体中文](../cn/compaction.md)

A summary prompt can change while both arms still pass. To establish that the new instructions reached the summarizer, check the prompt, the compaction event and the resulting thread together.

## Reproduce the built-in comparison

After [setup](quick-start.md), run from `backend/`.

```sh
ARCHIVE=$(mktemp -d)
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline compaction-observation --batch smoke --archive "$ARCHIVE"
```

[The experiment](../../experiments/compaction-observation.yaml) compares the prompt from LangChain 1.3.14 with the built-in template introduced by [#8114](https://github.com/bytedance/deer-flow/pull/8114). A supplies the old text. B selects the built-in template with `null`. Check `summary_prompt_hash` in each assembly. A regression test compares both template hashes with the installed packages.

The test adapter registers existing observer fixtures for this invocation. The ordinary CLI refuses this design with `context_compaction.v1: no_provider`. After execution, the ordinary CLI can grade and report the sealed evidence.

| Task | Common setup | Expected result in both arms |
| --- | --- | --- |
| [compaction-single](../../tasks/compaction-single/task.yaml) | Three turns, threshold 5 messages | One compaction on turn 3 |
| [compaction-none](../../tasks/compaction-none/task.yaml) | Same turns, threshold 100 | Zero events, confirmed by independent evidence |

Expect **two eligible pairs** and both arms passing both. In `trial_checks` find `facts["summary-request.template_markers.active_user_requirements"]` for the single event. A reports **0** and B **1**. The task checks a valid receipt without knowing the arm. [CI](ci.md) checks the direction. Both arms get the [same synthetic summary](../../scripted/compaction-single.yaml). This experiment measures prompt delivery and persistence. It leaves real summary quality open.

### Follow one event

1. Identify the event by the host's run, turn, thread and task identifiers. The `context_compaction.v1` record contains hashes and counts. A matching content hash alone cannot identify the run.
2. Compare the four source hashes, in order, with the first two turns. Verify the lead caller, third turn and two kept messages.
3. Match the output hash to the scripted summary and stored `summary_text`. Confirm the current request appears once and the four compacted messages are absent from stored messages.
4. Check there is one summarizer call in the same run and its journal receipt names the same output. Drill down into [the checks](../../tasks/compaction-single/probe.py) for a mismatch.

## Replace the template and reverse the contrast

Try the built-in prompt as A and a shorter template as B. Two repetitions exercise both execution orders. Use a fresh archive and the same two tasks.

```sh
CASE=$(mktemp -d)
cat > "$CASE/reverse.yaml" <<'YAML'
name: reverse-template
declared_lever: summarization.summary_prompt
model:
  name: scripted
  display_name: Scripted
  use: scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel
  model: scripted
trials: 2
tasks: [compaction-single, compaction-none]
arms:
  control:
    config:
      summarization:
        summary_prompt: null
  treatment:
    config:
      summarization:
        summary_prompt: "Summarize the following conversation: {messages}"
YAML
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline "$CASE/reverse.yaml" --batch pilot --archive "$CASE/archive"
```

Look for **four eligible pairs**, with A **1** and B **0** in each `compaction-single` repetition. Both `compaction-none` pairs must still confirm zero events. The repository smoke policy expects the original direction and sample size. Set separate expectations for this new YAML.

The first user turn quotes `## ACTIVE USER REQUIREMENTS`. Searching the entire request would count the quote. The scripted summarizer counts only the instruction prefix up to the first opening `<messages>`, `<existing_summary>` or `<new_messages>` tag followed by a newline. With a direct `{messages}` substitution, the middleware supplies the latter boundaries. Reserve these tags for history. Put measured markers before them.

A measured zero means the prefix was found. Missing or malformed counts, an unknown boundary or a different number of compactions than the task requires make the trial unscorable. The pair then drops out of both pass rates.

## Distinguish silence from a measured zero

Callbacks are asynchronous. A clean Gateway shutdown alone cannot prove delivery. The collector requires a single registration in the served application, closure after shutdown, and agreement with `summary_result` in the journal and `summary_text` in state. It also reconciles ordered source hashes with messages available before that pass or in its run's requests. It cannot reuse a journal message or claim one still in state.

| Situation | Manifest or report | How to interpret |
| --- | --- | --- |
| Not selected | No entry, reason in plan | No observation requested |
| Events confirmed | `complete`, `expected` equals count | Score the checks |
| Zero confirmed | `complete`, `expected: 0`, `no_events_confirmed` | Score the negative control. The model still ran |
| Missing | `missing`, `unobserved` | Inspect the reason |
| Partial | `partial`, `partial_evidence` | Treat the recorded count as unconfirmed |
| Verification failed | `unverified` | Inspect seals, identity and scope |

Grade recomputes counts, run associations, compacted counts, source hashes and the final output from sealed `events.jsonl` and `state.json`. It checks the caller against the plan. Inspect `basis`, `expected` and any `reason`. A malformed record, missing message list or wrong scope invalidates the affected trial. Other eligible pairs can still produce a report.

## Limits of the observation

- Check `gateway.log` for a callback drain timeout and the worker log for arrivals after closure. The journal is best effort. A lost entry, failed or abandoned summary, inconsistent receipt, incomplete turn or another task's event can leave partial coverage. A completed scripted lead and summarizer are needed here.
- An injected reminder, an uploaded message with a preamble in state, or indistinguishable duplicate content can prevent reconciliation. Redaction that changes the journal or summary breaks verification.
- The host is the only source for kept counts and transform fields. With several passes or another history remover, source membership cannot prove which pass removed each message. Only the last summary has a second output hash.
- Some completion conditions are known only to the worker. Grade cannot independently rederive all of them. A party able to rewrite and reseal the entire archive can misrepresent them. Keep the original private.

---

[Evidence and observers](evidence.md) · [Read a report](reports.md) · [CI integration](ci.md)
