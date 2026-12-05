# PostgreSQL and WeKnora: start with an empty database

This extension reuses an existing WeKnora service. It does not deploy WeKnora or create the PostgreSQL schema by default. **If you already have a working Knowledge Platform database, reuse it and skip the empty-database initialization below.**

## 1. Set environment variables

Copy the five variables from the [README's environment variable example](../../../README.md#environment-variables) to the **target DeerFlow checkout's private `.env` or Gateway runtime environment**, and replace the placeholders. Do not create a `.env` in the extension source directory: DeerFlow's extension manager rejects installation sources that contain it. Do not commit your actual `.env`.

| Variable | Purpose |
| --- | --- |
| `WEKNORA_TENANT_ID` | Optional numeric WeKnora space ID for initial registration, not a knowledge base ID. If unset, ordinary initialization creates only the table. Required to refresh an existing connection. |
| `WEKNORA_BASE_URL` | The WeKnora root URL reachable by Gateway. The example uses a Docker service alias. Do not append `/api/v1` or use `localhost` when it would point at the wrong container. |
| `KNOWLEDGE_PLATFORM_DATABASE_URL` | The Knowledge Platform PostgreSQL connection string. The example references the deployment's existing `DATABASE_URL`. If it is undefined or you need a separate database, set this variable to the target DSN explicitly. |
| `WEKNORA_USER_KEY` | Read credential for browsing knowledge bases and documents and for retrieval in chat. Grant only the necessary permissions in WeKnora. |
| `WEKNORA_ADMIN_KEY` | Required only when management is enabled, for operations such as model management, uploads, and retrieval settings. Use a credential distinct from the read key. |

Set `KNOWLEDGE_PLATFORM_DATABASE_URL` in both the installation shell and Gateway's runtime environment. Only Gateway needs the actual key values; do not pass them to initialization commands. Using separate variable names for the same upstream key does not give it two sets of permissions.

## 2. Initialize the schema and register the connection

### Choose an operation

| Scenario | Installer options |
| --- | --- |
| Install the extension without touching the database | No flags |
| Install for the first time and initialize an empty database | `--init-db` |
| Create the table or register a connection for an installed extension | `--init-db-only`; does not reinstall the extension or sync dependencies |
| Reinstall after uninstalling and refresh a single connection from the environment | `--init-db --replace-connection` |
| Refresh a single connection without reinstalling | `--init-db-only --replace-connection` |

Initialization uses the migration role you specify. Gateway's runtime role does not need permission to create tables. If the deployment already has a working connection, do not rerun initialization.

### Run initialization

Set `DEER_FLOW_PROJECT_ROOT` and `KNOWLEDGE_PLATFORM_DATABASE_URL` in the installation shell. Then run one of the following commands from the **extension source directory**. These examples assume the extension is installed. Use `--init-db` instead for a first installation.

- **PostgreSQL in Docker** (no need to publish the database port):

  ```bash
  PGDATABASE=deerflow PGUSER=postgres bash ./install.sh --init-db-only \
    --postgres-container deerflow-docker-postgres-1 --runtime-role deerflow
  ```

  The container must be running, and the migration role must be able to sign in over its Unix socket. Replace the example container, database, and role with your actual values. If `WEKNORA_TENANT_ID` or `WEKNORA_BASE_URL` is not set in your shell, the installer uses Docker Compose to read it from the target DeerFlow `.env` or the file specified by `DEER_FLOW_COMPOSE_ENV_FILE`. Values in the shell take precedence.

- **PostgreSQL reachable directly from the host** (requires local `psql`):

  ```bash
  PGHOST=db.example.internal PGDATABASE=deerflow PGUSER=migration_owner \
    WEKNORA_TENANT_ID=123 WEKNORA_BASE_URL=https://weknora.example.internal \
    bash ./install.sh --init-db-only
  ```

  Replace `123` and the address with your actual values. Configure credentials through libpq, for example with `PGPASSFILE`, rather than putting a password in the command. Set `PGPORT` if needed. In either example, `PGDATABASE` must match the database name in the runtime DSN. Confirm that both connections point to the same PostgreSQL instance.

### Verify registration and grants

- **With a space ID:** After creating the table, the installer attempts to register a **read-only connection** in the empty initial policy. `UPDATE 1` means registration succeeded. If you see `UPDATE 0`, check whether a connection is already registered; do not drop the table and retry. Running the installer again does not overwrite existing data.
- **Without a space ID:** The installer creates the table without registering a connection. The database stores only the variable names for the keys; their actual values stay in Gateway's environment.
- **Optional grants:** `--runtime-role deerflow` grants that role `USAGE` on the `knowledge_platform` schema and `SELECT` and `UPDATE` on `knowledge_platform.state`, in the same transaction as table creation. It does not grant permission to create or drop tables. The role must already exist, match the username explicitly set in the runtime connection string, and be different from the migration role. Without this flag, the installer changes no permissions; grant access separately if needed.

### Refresh a single connection on reinstall

Ordinary installation, initialization, and uninstall preserve an existing connection. Before changing the WeKnora address or space, **stop all Gateway instances that use this policy, including replicas on other machines**. In the **target DeerFlow** repository root, update `.env` with the actual `WEKNORA_TENANT_ID` and `WEKNORA_BASE_URL` and update both keys used by Gateway. Clear any stale export of the space ID or address from the installation shell first; in Docker mode, shell variables take precedence over `.env`. When connecting directly to PostgreSQL, supply both variables in the installation shell.

If you have already removed the extension with the official uninstall command, run the following from the extension source directory. Set `DEER_FLOW_PROJECT_ROOT` and `KNOWLEDGE_PLATFORM_DATABASE_URL` first:

```bash
# Reinstall the extension, then replace its single WeKnora connection using the current environment.
PGDATABASE=deerflow PGUSER=postgres bash ./install.sh --init-db --replace-connection \
  --postgres-container deerflow-docker-postgres-1 --runtime-role deerflow
```

If the extension is still installed, or installation succeeded but the database step failed, do not reinstall. Correct the problem and change `--init-db` to `--init-db-only`, keeping `--replace-connection`. Do not copy `--runtime-role deerflow` if your deployment has no separate application role.

After the switch succeeds, recreate and start each Gateway with the updated environment. If the refresh fails, leave Gateway stopped. An old Gateway reading the new connection could send the old key to the new address; a new Gateway started too early could send the new key to the old address.

The refresh updates the connection in `knowledge_platform.state` in place. It does not delete tables, knowledge bases, documents, or existing platform settings. It refuses to change policies containing multiple connections, explicit grants, or a format not produced by the installer. If the space or address changes, the new connection is read-only. If both the target and the credential variable names are unchanged, the existing management setting is preserved. Actual keys are not stored in PostgreSQL. If you only rotate keys for the same address and space, update Gateway's environment and recreate the container; there is no need to refresh the database or rebuild the image. PostgreSQL reports `WeKnora connection updated.` when the connection changes, or `WeKnora connection unchanged.` when the configuration already matches.

### Run the SQL manually or enable management

You can also run these commands manually as a role with migration privileges. Set `PGHOST`, `PGDATABASE`, `PGUSER`, and your libpq credentials explicitly rather than relying on the default database. For Docker, run `psql` in the target container and pipe the host's SQL file to `-f -` on standard input.

```bash
# Skip this command if the table already exists.
psql -X -v ON_ERROR_STOP=1 --single-transaction \
  -f deerflow_extension_knowledge_suite/platform/migrations/001_initial.sql

# Run only for an empty policy with no registered connection.
psql -X -v ON_ERROR_STOP=1 \
  -v tenant_id="$WEKNORA_TENANT_ID" -v base_url="$WEKNORA_BASE_URL" -v management_enabled=false \
  -f deerflow_extension_knowledge_suite/platform/migrations/seed-weknora-connection.sql
```

If management is needed from the first registration, manually change `management_enabled=false` to `true` in the registration command, set DeerFlow's `config.management_enabled: true`, and grant the management key the necessary WeKnora permissions. For an existing read-only connection, an administrator must update the current policy. Rerunning initialization does not change its permissions.

## 3. Verify

After installing the extension and starting the target DeerFlow Gateway, sign in and open **Extensions → Knowledge Center**. Check the knowledge base list, then select a knowledge base or file using **Knowledge Base Scope** in chat. If the knowledge base is not accessible, check the tenant ID, connectivity from Gateway to WeKnora, the read key's permissions, and the PostgreSQL connection. Do not include account keys when reporting an issue.
