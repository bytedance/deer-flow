# Session capability scope

A thread can narrow which Skills and MCP installations the lead agent may use
for that conversation. The globally enabled set stays the outer bound: a scope
only removes entries and never adds capabilities the operator or the user's
authorization does not already allow. This gives an ordinary chat the same
"only these capabilities" property a custom agent gets from its `skills`
allowlist, without creating a persistent agent definition.

This document covers the backend contract. The picker UI is a separate change.

## Semantics

The persisted selection has two independent categories:

```json
{
  "skills": ["data-analysis", "deep-research"],
  "mcp_plugins": ["…installation id…"]
}
```

- `null` — inherit the current default for the category (all enabled Skills,
  or the custom agent's / all enabled MCP installations).
- `[]` — select none of the category.
- a list — select exactly these entries.

The effective set is recomputed on every turn:

```
effective = agent allowlist (None = all) ∩ thread scope ∩ live enabled/authorized catalog
```

Because the last intersection is live, disabling a Skill or MCP server, or
revoking a provider grant, takes effect on the next turn without rewriting the
stored scope. It also means a stored name that has become unavailable is
harmless.

Skill names are the same names used by `AgentConfig.skills`. MCP entries are
installation IDs (the `id` returned by `GET /api/capabilities/installations/mcp`),
not server display names, so a renamed server keeps its selection.

Built-in tools are outside the scope. The scope narrows Skill discovery /
slash activation and MCP tool binding; it cannot remove file, bash, search or
other configured tools.

## API

Requires `threads:read` (GET) or `threads:write` (PUT) and the same ownership
check as the other thread routes.

```http
GET /api/threads/{thread_id}/capability-scope
```

```json
{"thread_id": "abc123", "skills": null, "mcp_plugins": null}
```

`PUT` is a full replacement; send `null` for a category to reset it.

```http
PUT /api/threads/{thread_id}/capability-scope
Content-Type: application/json

{"skills": ["data-analysis"], "mcp_plugins": []}
```

The response echoes the normalized selection (duplicates removed, stable
ordering). Unknown fields are rejected with `422`.

`PUT` validates every entry against the caller's current catalog:

- Skills must be enabled and visible to the caller.
- MCP entries must be enabled, selectable installation IDs from the deployment
  or the caller's personal MCP configuration.

An entry outside that catalog is rejected with `422` rather than silently
dropped. Write-time validation is a usability guard; runtime re-intersection is
the enforcement point.

Changing the scope is a setting, not conversation activity, so it does not
refresh the thread's `updated_at`.

## Trust boundary

The scope is stored in thread metadata under `deerflow_capability_scope` and
pinned at run admission under the server-owned run-context key
`__deerflow_capability_scope` (written into both `configurable` and `context`).

Clients cannot write either form:

- `POST /api/threads` and `PATCH /api/threads/{thread_id}` strip the metadata
  key; only the validated scope route writes it.
- Run admission clears the key from both run-config sections before resolving
  the stored value (`inject_authenticated_user_context` scrubs every
  server-owned context key). A forged `body.config` copy therefore cannot
  narrow — or widen — the run.

A storage failure while resolving the scope logs a warning and proceeds
unscoped. The scope narrows user intent; authorization and enable-state
enforcement stay in the existing Skill/MCP paths, so an infrastructure error
must not fail an otherwise admissible run.

## Composition

- **Branches** inherit the source thread's stored scope when the branch row is
  created, then can change it independently.
- **Subagents** inherit the lead agent's effective skill set and MCP selection
  through the run metadata (`available_skills` / `mcp_plugins`), so delegation
  cannot widen what the parent could use.
- **Bootstrap assembly** (agent creation) ignores the scope so setting up a
  custom agent is not constrained by a chat selection.
- **Scheduled runs** go through normal run admission, so they honor the scope of
  the thread they run in.
