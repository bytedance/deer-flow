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

Comments and other updates reset the inactivity clock. The workflow removes
`stale` when an item receives new activity. Maintainers can add `keep-open` to
exclude an issue or PR from this policy; `P0` and `P1` are also excluded.
PRs labeled `reviewing` and draft PRs are excluded while they remain in those
states. The older `priority-close` label is separate from this policy.

To preview the action, run the workflow manually with `dry_run` enabled (the
default for manual runs). To apply it manually, disable `dry_run`. Scheduled
runs apply the policy automatically. The workflow uses the repository's
`GITHUB_TOKEN` with issue and PR write permissions; it does not check out or
execute contributor code.
