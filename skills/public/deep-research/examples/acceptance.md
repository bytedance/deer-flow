# Offline acceptance walkthrough

These fictional reports are local fixtures. For a behavioral comparison, give the agent only the two weekly report files and the applicable prompt below, not this answer key. Use the same model, budget and supplied materials for baseline and enhanced Skill runs; no network is needed for the supplied data.

## Agent behavior controls

The first four cases in [evals/evals.json](../evals/evals.json) define the draft review, correct-answer control, insufficient-input checks and ordinary short-answer control. The attached files named by each case are the only source inputs for that run. Grade the actual report and tool trace against the expectations; do not pass the expectations to the agent.

## Reproduce arithmetic from the repository root

~~~bash
python skills/public/deep-research/scripts/check_percent_change.py --baseline 10 --current 8 --baseline-unit minutes --current-unit minutes --claimed-percent=-40
python skills/public/deep-research/scripts/check_percent_change.py --baseline 10 --current 8 --baseline-unit minutes --current-unit minutes --claimed-percent=-20
python skills/public/deep-research/scripts/check_percent_change.py --baseline 10 --current 11 --baseline-unit minutes --current-unit minutes --claimed-percent=10
python -m pytest tests/skills/test_deep_research_evidence.py -q
~~~

The first command reports mismatch (computed -20, exit 1). The second and third report match (computed -20 and 10; exit 0). The tests exercise the helper without a model or network. The table, counterevidence, causal-gap and short-answer behaviors need a separate agent run against the prompts above; passing arithmetic tests alone does not establish them.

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
