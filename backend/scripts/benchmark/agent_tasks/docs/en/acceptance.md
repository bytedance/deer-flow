# Release checks

[All guides](../../README.md) · [简体中文](../cn/acceptance.md)

A release candidate should let a contributor specify a single configuration, context, Harness or Skill change on a shared host, run the same tasks with controlled permissions and produce verifiable paired results. The maintainer sets the cases and acceptable outcomes. CI checks that policy against the specified version. A report alone cannot establish causality, live model improvement or production savings.

## Acceptance by capability

| Stage | Supported behavior | How to verify |
| --- | --- | --- |
| S0 Baseline and compatibility | Read older flat outputs, plans, tasks and seals | Regrade without modifying inputs. Missing evidence and foreign records must stay out of the denominator |
| S1 Intervention rules | Plan, Run, Grade and Report use a frozen comparison policy | Require distinct config assemblies. Permit identical source descriptors. Limit Skill edits to the body. Reject unknown or altered policies |
| S2 Source materials | Local revision, per-arm patch, staged trees, preview and runtime receipts | Run calibration, boundaries and prompt stability in a clean shallow clone. Tampering with patches, working tree, origins or receipts should stop execution or exclude a trial |
| S3 Evidence | Native delivery, events and state, plus request and compaction fixtures in tests | The ordinary CLI refuses a missing required provider. Distinguish measured zero, missing, partial and corrupt evidence. Other pairs remain usable |
| S4 Budget boundary | Calibrate the same input before comparing three windows | Follow the [budget guide](middleware.md). Only the old guard at exact fit should fail. Exclude drift. Detect equal-length substitutions |
| S5 Prompt stability | Ordinary tool result with retry and first durable field | Follow the [stability example](middleware.md). A fails twice and B passes twice. Require matching tool IDs and receipts |
| S6 Versioning and regrading | Execute a design once and append grades and reports | Grade the same execution twice. Verify stable evidence, exact grade links and continued access to older reports |
| S7 Turn materials | Structured turns, upload timing, snapshots and final delivery | The [two- and six-turn tests](tasks.md) cover #3912. Check blocking, rereads, retry arguments and final output separately. An early stop must not expose future inputs |

The [compaction example](compaction.md) fixes the summary, verifies the delivered instruction and confirms a negative control. [Skill comparisons](skills.md) include a file-only run and two isolated resource profiles. Scripted actions cannot measure whether a live model would follow the guidance spontaneously.

## Review a candidate

1. Record target, candidate and actual tested commit, Python and uv versions from a clean integration checkout. If upstream changes, recheck the source patches and both observers. Dependency or prompt changes may need recalibration.
2. Install dependencies using [quick start](quick-start.md). The ordinary backend suites, strict blocking I/O tests and benchmark suite are independent. To reproduce CI PostgreSQL cases, run `uv sync --locked --group dev --extra postgres` from `backend/` and point `TEST_POSTGRES_URI` at a disposable test database. Keep it separate from shared and production data.
3. For each [public experiment](experiments.md), check eligible pairs, cost coverage, expected failed checks and evidence. Skill examples need both Git objects. SQL examples also need the local images. Run [container isolation](environments.md) separately. Record passes, failures, skips and unexecuted checks separately.
4. Exercise both acceptance and rejection in the [CI policy](ci.md). Removing evidence, substituting a report, changing the expected revision or making the template markers identical must block acceptance. Check commands, links, regrading and version selection. Publish only reviewed summaries and control access to raw archives.

Run the following checks from the repository root. Live providers, external services and deployment need separate arrangements.

```sh
make check-agent-guidance
cd backend
make lint
make test-blocking-io
make test
make test-benchmark
PYTHONPATH=.:tests uv run --no-sync python -m support.agent_tasks_ci --archive "$(mktemp -d)" --expected-head "$(git rev-parse HEAD)"
```

Keep a review note with the tested SHA, environment, commands, test counts and skip reasons. For each experiment retain the grade and report IDs, expected and actual pairs, cost denominator, failed checks and unresolved gaps. Compare against [the regression matrix](regression.md). Revisit the conclusion if only the aggregate passes.

## Outside this acceptance

- Installing production observers, live provider errors, cache billing, signature acceptance and genuine summary quality need independent measurements.
- Cross-Gateway or cross-dependency comparisons, automatic experiment selection, multi-arm inference and remote scheduling are outside v0.1.
- Untrusted patches and graders need additional isolation and review. Digests detect drift within a trusted archive. They cannot prevent replacement of the entire evidence set.

---

[Regression matrix](regression.md) · [CI integration](ci.md) · [Architecture](arch.md)
