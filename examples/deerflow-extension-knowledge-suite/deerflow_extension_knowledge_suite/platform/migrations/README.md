# PostgreSQL knowledge-platform migrations

- Fresh installs: the schema owner applies 001_initial.sql. Its sole table is
  knowledge_platform.state. Reapplying it never replaces an existing row or revision.
- Runtime database grants: USAGE on schema knowledge_platform and SELECT and
  UPDATE on knowledge_platform.state. Do not grant the runtime role DDL.

- Connection setup: `seed-weknora-connection.sql` registers the first connection; `replace-weknora-connection.sql` updates an explicit target. See the [PostgreSQL and WeKnora guide](postgresql.md).
