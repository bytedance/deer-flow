# Merge Queue regression pilot (report only)

This implements the first experiment of [RFC #9862](https://github.com/bytedance/deer-flow/issues/9862), based on the [14-day regression sample](https://github.com/bytedance/deer-flow/issues/9862#issuecomment-8145806508) proposed by @WillemJiang. It does not enable Merge Queue, make checks required, replace existing CI, change branch protection, or write PR comments/statuses. The independent workflow runs on manual dispatch, actual `merge_group: checks_requested`, and PRs editing the pilot itself.

## Configuration

`.github/merge-queue-regressions.json` contains strict pytest node selectors, Playwright test titles, linked fix PRs, baseline counts, and review dates. JSON is used so the lightweight planning job needs no extra parser dependency. The initial 11 pytest selectors expanded to 85 cases in the source sample; the two Playwright cases cover model selection. A missing selector, skipped case, baseline count mismatch or mismatch in the exact Playwright test titles and multiplicities is reported as incomplete rather than successful; legitimate test changes should update the manifest by review. Exact last-failure dates are initially unknown per selector, rather than inferred from publication dates. Add a verified failure date and fix reference as it occurs, and review each entry 14 days after that failure. Retiring an entry only removes it from this sample, not the full suite. There is no automatic expiration. The test assertions fixed by #9956 and #9950 can be evaluated separately after stabilization.

## Run locally

From repository root, with the locked backend dev environment already installed:

```sh
python3 scripts/merge_queue_regressions.py plan --event workflow_dispatch --report regression-results/plan.json
python3 scripts/merge_queue_regressions.py run --suite backend --junit regression-results/backend.xml --report regression-results/backend.json
```

For the frontend, install pinned pnpm packages and Playwright Chromium as for existing E2E, then use the same command with `--suite frontend` and distinct output filenames. The pilot deliberately has no Playwright retries to expose initial failures separately; the existing full E2E policy is unchanged.

## Evidence and rollout

Every job checks out the exact event candidate, not the original PR head. On a merge group the planner compares the candidate with the event's base SHA, including every queued change. Only a confidently ordinary documentation-only diff skips the frontend sample; backend, unknown and unavailable diffs conservatively include it. Manual dispatch runs both. The plan records the SHA, manifest digest, paths, decision and expected sample counts. Each suite writes JSON and JUnit; failure, incomplete execution or missing artifacts never constitute a successful sample. A failed sample is visible but is not a required check. No credentials or write permissions are necessary.

In a later controlled trial, compare artifacts against full CI from the **same candidate SHA**, with identical relevant context, using the existing required checks. Record confirmed missed regressions, false blocks, missing/cancelled runs, runner minutes (including setup and queue wait separately), retries and queue-to-merge P95. The JSON runner duration only measures the test command, not job setup or waiting; use Actions job timing for total resource use. We do not infer savings from test timing alone. Before activating a smaller required set, maintainers must approve evidence and conservative full-suite fallback for high-risk or unknown changes. Full main and nightly CI remain unchanged. Batch experiments are a separate follow-up: merge limits do not consolidate CI builds.
