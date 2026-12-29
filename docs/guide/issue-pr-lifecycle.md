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
