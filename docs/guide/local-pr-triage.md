# Local PR triage

Run `python scripts/pr_triage.py snapshot.json` from the repository root to
get a JSON priority suggestion, evidence, and a maintainer next step for a
saved PR. The snapshot contains `repository`, `number`, `head_sha`, `title`,
and `diff`. Use the full diff for the specified head, and omit private data
and credentials.

Sign in to Codex before running the script. It uses the saved login, including
one stored under `CODEX_HOME`. Only runtime variables such as `PATH`, home,
temp, and locale settings are inherited. Authenticate ahead of time if you
normally use an API key exported in your shell.

The command reads at most 128 KiB each for the snapshot and the final analysis.
It reports provider rate limits from Codex's structured failure events. On
timeout it stops the Codex launcher and worker before reporting `timeout`.
With `completed`, check the evidence before using the suggested priority.
