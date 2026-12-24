# Offline acceptance walkthrough

These fictional reports are local fixtures. For a behavioral comparison, give the agent only the two weekly report files and the applicable prompt below, not this answer key. Use the same model, budget and supplied materials for baseline and enhanced Skill runs; no network is needed for the supplied data.

## Agent behavior controls

The four cases in [evals/evals.json](../evals/evals.json) define the draft review, correct-answer control, insufficient-input checks and ordinary short-answer control. The attached files named by each case are the only source inputs for that run. Grade the actual report and tool trace against the expectations; do not pass the expectations to the agent.

## Reproduce arithmetic from the repository root

~~~bash
python skills/public/deep-research/scripts/check_percent_change.py --baseline 10 --current 8 --baseline-unit minutes --current-unit minutes --claimed-percent=-40
python skills/public/deep-research/scripts/check_percent_change.py --baseline 10 --current 8 --baseline-unit minutes --current-unit minutes --claimed-percent=-20
python skills/public/deep-research/scripts/check_percent_change.py --baseline 10 --current 11 --baseline-unit minutes --current-unit minutes --claimed-percent=10
python -m pytest tests/skills/test_deep_research_evidence.py -q
~~~

The first command reports mismatch (computed -20, exit 1). The second and third report match (computed -20 and 10; exit 0). The tests exercise the helper without a model or network. The table, counterevidence, causal-gap and short-answer behaviors need a separate agent run against the prompts above; passing arithmetic tests alone does not establish them.
