# Inactive issues and pull requests

This policy follows GitHub's [inactive issue workflow guide](https://docs.github.com/en/actions/tutorials/manage-your-work/close-inactive-issues)
and draws on the [Apache Airflow stale workflow](https://github.com/apache/airflow/blob/main/.github/workflows/stale.yml)
and [Kubernetes PR policy](https://www.kubernetes.dev/docs/guide/pull-requests/).
These projects use explicit inactivity notices and allow exceptions for work
that needs to remain open.

The [stale workflow](../../.github/workflows/stale.yml) runs daily. After 30
days without an update, it adds `stale` and posts a reminder. After another 60
days without activity, it closes the issue or pull request with a comment. The
daily schedule means either step can occur a little after the threshold.

Comments reset the inactivity clock. For pull requests, the
[triage workflow](../../.github/workflows/triage.yml) removes `stale` when
contributors push new commits, including on fork PRs. Maintainers can add
`keep-open` to exclude an issue or PR from this policy. Items labeled `P0` or
`P1` are also excluded. PRs labeled `reviewing` and draft PRs are excluded
while they remain in those states. The older `priority-close` label is separate
from this policy.

Before each stale scan, the workflow checks GitHub's linked PR relationships.
An open PR updated within the last 30 days protects its issue with the
`active-pr` label. The workflow also removes `stale` from a protected issue,
including one marked stale before the PR was updated. When no linked PR remains
active, it removes `active-pr` and the normal issue inactivity policy resumes.
The check uses PRs that GitHub associates as closing or manually linked work;
a PR that only mentions an issue without linking it does not qualify.

To preview the action, run the workflow manually with `dry_run` enabled (the
default for manual runs). To apply it manually, disable `dry_run`. Scheduled
runs apply the policy automatically. The stale job uses the repository's
`GITHUB_TOKEN` to label and close items and uses Actions write permission to
save scan progress between runs. Both workflows operate on GitHub metadata.

## Opt-in review routing (dry-run pilot)

The routing configuration is separate from CODEOWNERS and branch protection.
[review-routing.json](../../.github/review-routing.json) lists volunteer GitHub
logins in priority-ordered routes. Broad areas reuse the existing triage
classification; narrower routes use directory prefixes. For example, a
volunteer who explicitly opts into memory can be added to the memory route.
The initial file has no volunteers. Put a login in `paused` to suspend all
its routes, or remove it from the configuration to withdraw.

The planner skips draft and closed PRs, considers original and new paths for
renames, excludes the author, pending or previously requested reviewers
(including removed requests), and anyone who already reviewed. Matching
routes prefer an already selected volunteer, otherwise choose one eligible
volunteer by stable PR-number rotation. At most two distinct reviewers are
proposed per run. Route ordering decides which areas get priority when the
cap is reached.

The advisory job runs after normal triage, with read-only permissions and
the code and configuration from the trusted base SHA, even for fork PRs.
It checks the live head, base and complete changed-file fingerprint before
reporting. Its run summary reports matched routes, proposed reviewers and
routes with no new proposal. An unmatched route is not the same as a failed
check. No review requests, comments, labels, grants or merge requirements
are added by routing. Existing triage still performs its normal labeling.

For a local, offline historical replay, provide a JSON array of PR metadata
(each row has `number`, `author` (login), `changed_files`, and `files` from
the paginated GitHub pull-request files endpoint; each file has `filename`
and optionally `previous_filename`). Run:

```bash
python3 scripts/replay_review_routing.py sample.json --simulate
node --test .github/tests/review-routing.test.cjs
```

The replay uses the checkout's actual triage rules and the same planner. It
counts incomplete inputs separately and reports overlap and reviewer load.
The optional simulated pool is fictional; historical replay does not model
real review-request history or permissions. The live dry-run excludes
actual review history, but does not persist hypothetical requests, so a
synchronize event may repeat a proposed selection in the report. Before
enabling actual requests, agree on volunteer scopes, verify requestability
and notification delivery, and implement durable per-PR routing state
(including newly relevant areas and the lifetime cap). This pilot cannot
send review requests even if its configuration is changed.
