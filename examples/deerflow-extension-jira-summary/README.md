# Jira Cloud issue summaries

An opt-in, operator-installed example that summarizes a Jira Cloud issue when
an authorized user mentions the bot. It requires DeerFlow's signed webhook
capability and a model invocation grant. No issue data is sent to the model until
the webhook signature and Jira project, author, comment, and mention are checked.

See the [Jira issue-summary guide](../../backend/docs/JIRA_ISSUE_SUMMARY.md) for
installation, the required grants and environment, and local verification.
