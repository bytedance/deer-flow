# Local PR triage

Run `python scripts/pr_triage.py snapshot.json` from the repository root to
get a JSON priority suggestion, evidence, and a maintainer next step for a
saved PR. The snapshot contains `repository`, `number`, `head_sha`, `title`,
and `diff`. Use the full diff for the specified head.

The script sends the snapshot, including the full diff, to Codex for analysis.
Codex may process it remotely. Keep credentials and private data out of the
snapshot. Use a dedicated, trusted environment without write-capable integrations.
The script passes `--ignore-user-config` to skip the Codex user configuration
and excludes `OPENAI_BASE_URL` and API keys from the child environment.

Sign in to Codex before running the script. It uses the saved login, including
one stored under `CODEX_HOME`. Relative paths in `CODEX_HOME` are resolved from
the directory where you run the script. Add the Codex installation to `PATH`
so the script can find its executable or the npm launcher on Windows.

The command reads at most 128 KiB each for the snapshot and the final analysis.
It reports a provider rate limit if any structured Codex failure event
reports one. On timeout it stops the Codex launcher and worker before
reporting `timeout`.
With `completed`, check the evidence before using the suggested priority.
