# Claim-to-evidence mapping

Use this reference for the research workflow described in SKILL.md, not every answer.

1. Identify the key factual, calculated and inferred claims in the requested report. Record who or what each claim covers, the period and the metric.
2. Locate specific passages in the available material. Preserve existing citation IDs and format. Record the source and a usable locator (page, section or line) with each exact excerpt. Distinguish an excerpt compared with supplied text from one whose text could not be checked; do not claim authenticated provenance from a model-supplied quote.
3. Label each passage as supporting, contradicting, qualifying or providing context for the claim. Keep counterexamples; use multiple rows for multiple passages where needed. Do not treat copies of the same material as independent sources.
4. Separate observations, arithmetic and inference. For quantities, record the inputs with units, time period, denominator and formula. Check the calculation when possible; when a baseline is missing, the denominator is zero or units are incompatible, report that it cannot be recomputed as given. A correct calculation cannot repair a wrong transcription, establish provenance or prove a causal claim.
5. Narrow unsupported assertions; state missing evidence rather than inventing it. Include the table or a compact equivalent when delivering the substantial research report. Do not require additional searches or model review solely to complete a table.

## Table template

| Claim ID and text | Type (observation / calculation / inference) | Scope (population, period, metric) | Source, locator and exact passage | Relation (supports / contradicts / qualifies / context) | Calculation: inputs, formula, result | Excerpt check and evidence gap |
| --- | --- | --- | --- | --- | --- | --- |
| C1 · ... | ... | ... | ... | ... | Not applicable or ... | Compared with supplied text / not checked; remaining gap ... |

For conflicting passages, repeat the claim ID on separate rows. When material is missing, record the gap; never invent a passage or mark an unchecked excerpt as verified. An excerpt comparison against supplied text is not proof that the source itself is authentic.

## Deterministic arithmetic (optional)

The bundled [Python helper](../scripts/check_percent_change.py) checks a signed percentage change from a positive baseline. Run these examples from the installed `deep-research` directory (or from `skills/public/deep-research` in a checkout):

~~~bash
python scripts/check_percent_change.py --baseline 50 --current 45 --baseline-unit seconds --current-unit seconds --claimed-percent=-10
python scripts/check_percent_change.py --baseline 50 --current 45 --baseline-unit seconds --current-unit seconds --claimed-percent=10
~~~

Both compute -10%. The first claim matches (exit 0); the second reverses the sign (exit 1).

The sign convention is 100 × (current − baseline) ÷ baseline: negative means a decrease, positive means an increase. Pass the claimed numeric percentage without a percent sign, using its reported decimal places. The helper compares after rounding to that precision (ties to even) and uses exact rational arithmetic. Inputs use finite plain decimals (up to 24 integer and 12 fractional digits). Both unit labels must match; normalize genuinely convertible values explicitly from the source before calling the helper. It does not convert units, infer missing inputs or evaluate arbitrary formulas.

It prints a JSON arithmetic result:
- `match` (exit 0): given inputs yield the reported percentage at the specified precision.
- `mismatch` (exit 1): the computed signed percentage differs.
- `not_checkable` (exit 2): an argument cannot be parsed, or the supplied inputs are insufficient or unsupported. The JSON includes the reason.

Nonzero exits include a diagnostic on stderr. Never use `match` as a source or semantic verification status. The helper checks supplied values only; a separate comparison to the original passage is still required.
