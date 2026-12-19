# Read a report

[All guides](../../README.md) · [简体中文](../cn/reports.md)

Start at the archive's `index.md`. Open the **specific** `reports/<report-id>/report.md` for the grade you intend to review. Use the adjacent `report.json` for automation. A later regrade can legitimately change the index selection. CI should [select by the current report event](ci.md).

## Read from the evidence outward

1. Verify the experiment, revision, batch, model and one declared change. Check the effective values and assembly paths. Configuration numbers, booleans and null can appear in the human report. Strings and objects are hidden there. A setup difference alone cannot establish an effect.
2. Read the coverage and exclusions before the rates. Review `unexpected_rows` and the reasons for lost trials on **each** arm. Unequal losses can bias which tasks remain.
3. In the trial table follow the links to the exact grade and private trial files. Check the scenario and the failed checks. Then read the selected observations and per-task outcomes. A trial with a recorded grade can still be outside the comparison.
4. Read cost coverage, cache position and `caveats`. Record the sample size with any proposed change. Preserve the exact version identifiers with the conclusion.

## Check the denominators

| Field under `paired` | Meaning |
| --- | --- |
| `planned_pairs` | All planned task and repetition combinations |
| `pairs_with_trials` | Planned combinations with **at least one** trial directory. An incomplete pair can count here |
| `pairs` | Eligible matched attempts. Both pass rates use this denominator |
| `cost_pairs` | Eligible pairs with metrics and no detected usage gap on either arm |
| `cost_excluded_pairs` | Eligible pairs omitted from cost comparisons |
| `excluded_pairs` | Excluded combinations and reasons. Inspect `excluded_trials_by_arm` too |
| `concordant` and `discordant` | Both passed, both failed, only A passed or only B passed |

`control_pass_rate` and `treatment_pass_rate` are fractions. `pass_rate_delta_pp` is 100 × (B − A) in percentage points. With zero eligible pairs the delta is `null`. An unavailable number shown as `N/A` is unknown. Token and time deltas in the CLI are relative changes over cost pairs only.

In the [prompt comparison](middleware.md), A passes 0/2 and B passes 2/2, a difference of **+100 percentage points**. Both tasks must appear in `discordant.treatment_only`. Verify that the only failed check is `system-stable` in A. Excluding either pair can leave the same percentage change while hiding a missing scenario.

## Trace an observation

The [prompt replay](middleware.md) has a successful tool receipt on both sides. In `trial_checks[]` find `system-stable-tool-result`, repetition 1. Both rows should be included. A has `system-stable.distinct_prompts = 2` in `facts` and fails `system-stable`. B has one distinct prompt and passes. This ties the difference to a particular behavior.

For [compaction](compaction.md), both arms pass. Look up `facts["summary-request.template_markers.active_user_requirements"]` and the matching `observations` rows. The count changes from 0 to 1. The adjacent negative control has `no_events_confirmed`. It still made model calls.

Task authors select paths under a check's `fields` with `report_fields`. Grade freezes that selection. Report prefixes each key with the check ID. Unavailable or non-numeric, non-boolean values appear as null. Older grades may have no selection. Review names and values for sensitivity before opting in.

In `backend/` set `REPORT` to the chosen version's **absolute path to report.json**. This reader prints the denominators and compact checks locally.

```sh
uv run --offline python - "$REPORT" <<'PY'
import json
import sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
paired = report["paired"]
print(report["experiment"]["name"], report["archive"]["report"])
for field in ("planned_pairs", "pairs_with_trials", "pairs", "cost_pairs", "pass_rate_delta_pp"):
    print(field, paired[field])
for row in report["trial_checks"]:
    print(row["task_id"], row["rep"], row["arm"], row["included"],
          row["failed_checks"], row["facts"])
PY
```

## Interpret cost without overstating coverage

- `arms.<arm>.cost` includes mean input, output, total tokens and elapsed time. `lead_turns` counts lead responses. Gateway usage can include subagents and middleware. Current Gateways also count subagent calls in the parent run. Middleware and older subagent records can add tokens without a call.
- Grade compares run usage with responses in the event stream. Missing, absent-usage or smaller run totals leave a lower bound with `usage_incomplete`. The pair can still contribute to quality. No metrics or a detected gap on either side removes it from every cost column.
- Providers may omit usage on subagent or middleware calls. The HTTP record cannot reveal every omission. Complete cost coverage here means **no detected gap**. Scripted tokens are estimates. Neither is a billing statement.
- An explicit zero cache read is measured. A missing count on any lead response gives `cache_read_tokens: null` and excludes that trial from cache aggregates. Inspect `cache_measured` and `cache_unreported`. Cache reads above input get `invalid_cache_read` and no ratio. Total-token coverage is independent. Regrade older evidence to distinguish omissions from zeros.
- The first arm can face a cold cache. When reads occur compare `cache_by_position` within the same position. With one repetition A always goes first. A second repetition reverses the order.

## Decide what to claim

The per-task `labels` include `no-lift`, `negative-delta`, `control-saturated`, `treatment-saturated` and `flaky`. A saturated control leaves no room for a higher pass rate on that sample. Review changes within tasks even when the aggregate delta is zero.

The report warns about fewer than three included repetitions per task or a gap under three percentage points. Larger numbers alone do not establish significance. There is no significance test. A deterministic regression can still require an exact invariant on one pair.

---

[Grading rules](grading.md) · [Archives and regrading](archive.md) · [CI integration](ci.md)
