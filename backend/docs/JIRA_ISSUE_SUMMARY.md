# Summarize a Jira Cloud issue from a comment

In one Jira Cloud project, mention a dedicated DeerFlow bot account in a new
issue comment. DeerFlow reads the issue's title, current status, and description
and posts a short AI-labeled summary as a comment on the same issue.

This integration is off by default. It works with a single Gateway process
serving one Jira Software or Jira Business project. It does not run a full
agent, expose tools or Jira credentials to the model, write issue fields, read
comment history or attachments, or respond to normal comments without the
bot mention. It skips restricted issues and comments, Jira Service Management
projects, and the bot's own comments.

## Set up one project

1. Create a dedicated bot account. Give it Jira's Browse Projects and Add
   Comments permissions only in the intended project. Create an
   [API token](https://support.atlassian.com/atlassian-account/docs/manage-api-tokens-for-your-atlassian-account/)
   that works with the site URL. Scoped tokens that require the
   `api.atlassian.com/ex/jira` endpoint are not supported by this integration.
2. Configure the Gateway environment using the Jira settings from
   [`.env.example`](../../.env.example). Set the Jira Cloud site, project key,
   bot account ID and email, API token, a dedicated webhook secret, and the
   comma-separated account IDs allowed to trigger summaries. A configured
   DeerFlow model handles the summary; optionally choose a named model.
3. In Jira's [webhook administration](https://developer.atlassian.com/cloud/jira/platform/webhooks/),
   register a signed webhook for new comments (`comment_created`), restricted
   to the selected project. Use the same secret, include the request body,
   and point it at `https://<your-deerflow-host>/api/webhooks/jira`. Expose
   that path through your existing HTTPS ingress; leave all other Gateway
   routes under their normal access controls.
4. As an allowed account, use Jira's mention picker to mention the bot. Plain
   text that looks like a mention is ignored. The summary appears on the same
   issue. To disable the integration, remove the webhook secret from the
   Gateway environment and restart.

The worker re-reads the canonical issue and comment before calling the model.
Issue text is sent to your configured model provider, so use a project whose
data you are permitted to share with that provider. Jira credentials are
used only by the Gateway. The webhook needs valid SHA-256 authentication even
when Gateway session authentication is disabled.

The webhook acknowledges queue admission, not successful delivery. The
bounded queue and duplicate tracking are process-local; a restart can drop
queued work or forget recent deliveries. The Gateway refuses admission in
declared multi-process deployments. When a reply fails with an uncertain
outcome, DeerFlow does not automatically retry the comment POST. Check the
issue before asking the bot again.

## Verify locally

`cd backend && uv run pytest tests/test_jira_issue_summary.py -q` drives the
Gateway route with a signed synthetic webhook, a simulated Jira REST API, and
a fixed model response. It makes no live Jira or model calls.
