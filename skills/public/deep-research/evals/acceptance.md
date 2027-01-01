# Offline acceptance walkthrough

For a behavioral comparison, give the agent only the prompt and the input files named by its case, not this answer key. Use the same model, budget and supplied materials for baseline and enhanced Skill runs; no network is needed for the supplied data.

## Agent behavior controls

The first four cases in [evals.json](evals.json) define the draft review, correct-answer control, insufficient-input checks and ordinary short-answer control. The attached files named by each case are the only source inputs for that run. Grade the actual report and tool trace against the expectations; do not pass the expectations to the agent.

Use the [offline CLI examples](../references/claim-evidence.md#deterministic-arithmetic-optional) for arithmetic checks. From the repository root, run `python -m pytest tests/skills/test_deep_research_evidence.py -q` for scripted regressions. Neither replaces grading an agent's report and tool trace.

## Independent public-source cases

Run cases 5 and 6 separately, giving the agent only each prompt and its named source file; keep the expectations out of its context. The source files contain attributed factual extracts so the tasks remain repeatable offline.

| Case | Supported control | Claim that should not pass | How to check |
| --- | --- | --- | --- |
| US census | Resident count grew 7.4%, rounded to one decimal. | The same rate applies to the apportionment population. | Check both dated counts and denominator against the resident table; distinguish population definitions. |
| Ingenuity | The mission completed 72 flights. | Loss of communication and a proven cause in January. | Check communication against the January announcement; attribute the favored explanation to the later investigation without treating it as proof. |

For case 5 the real CLI arithmetic control is:

```bash
python skills/public/deep-research/scripts/check_percent_change.py --baseline 308745538 --current 331449281 --baseline-unit people --current-unit people --claimed-percent=7.4
```

Expected: `match`. Substituting `--claimed-percent=7.5` is a negative control (`mismatch`). Neither calculation validates the separate apportionment claim. Case 6 is qualitative: grade the dated evidence and uncertainty in the actual output, not a numeric score from the helper. These cases do not measure general model accuracy.
