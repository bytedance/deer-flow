# DeerFlow Knowledge Suite

**Connect [WeKnora](https://github.com/Tencent/WeKnora) knowledge bases to [DeerFlow](https://github.com/bytedance/deer-flow).** Manage WeKnora knowledge bases, documents, and models from **Extensions → Knowledge Center**, and choose what to search directly in chat. WeKnora still stores, parses, and indexes documents and runs retrieval.

> **PostgreSQL is required. PostgreSQL 16 has been verified; SQLite is not supported.**
> Set `KNOWLEDGE_PLATFORM_DATABASE_URL` to the target database. You can reuse DeerFlow's existing PostgreSQL database. The extension stores WeKnora connection settings and access policies in `knowledge_platform.state`.

### Features

- **Knowledge base management.** Administrators can create, edit, and delete knowledge bases and configure RAG or Wiki indexing, model assignments, and chunking. Users can browse the knowledge bases they are allowed to access.
- **Documents and parsing.** Administrators can upload files or folders in batches, enter and edit documents manually, manage tags, check parsing progress, and cancel or reprocess documents where supported. Users can browse authorized documents, chunks, and tags. Manual Markdown bodies over 262,144 characters are preview-only; administrators can still rename those documents.
- **Wiki and graphs.** Administrators can edit Wiki pages, manage the page tree, view and restore previous versions, and run Wiki maintenance. Users can browse pages, the page tree, and the graph for authorized knowledge bases with Wiki enabled.
- **Model management.** Administrators can create, edit, and delete text, embedding, and reranking models, test connections, and update model API keys.
- **Retrieval settings.** Administrators can configure vector and keyword retrieval, hybrid ranking fusion, and the default reranking model and thresholds for a WeKnora space. Users can query authorized knowledge bases under the active retrieval policy.
- **Chat retrieval.** Administrators and users can search all authorized knowledge bases, select particular knowledge bases or documents, or turn knowledge base retrieval off for the current chat.

## Install and enable

Have DeerFlow, WeKnora, PostgreSQL, and `uv` ready. The extension has been verified with Python 3.12, DeerFlow harness 2.3.0-dev / extension API 0.2.13, the WeKnora v0.8.3 API, and PostgreSQL 16.

### 1. Install the extension

The extension source is included in the DeerFlow repository under `examples/deerflow-extension-knowledge-suite/`. If you are switching from the legacy extensions, back them up and disable them first as described in [Migrating from the legacy extensions](#migrating-from-the-legacy-extensions).

Run the following from the DeerFlow repository root:

```bash
# Enter backend/ and install the extension with DeerFlow's extension manager.
cd backend
uv run --frozen --no-group extensions deerflow extensions install \
  ../examples/deerflow-extension-knowledge-suite --yes --required

# Return to the DeerFlow repository root.
cd ..
```

### 2. Configure WeKnora

#### WeKnora service

WeKnora runs as a separate service. If you have a working instance, sign in to the target space. For a new deployment, clone [Tencent's WeKnora repository](https://github.com/Tencent/WeKnora) into a deployment directory outside the DeerFlow repository. This extension has been verified with `v0.8.3`:

```bash
git clone --branch v0.8.3 --depth 1 https://github.com/Tencent/WeKnora.git WeKnora
```

Enter `WeKnora/` and follow the [official WeKnora Docker Compose instructions](https://github.com/Tencent/WeKnora/blob/v0.8.3/README.md#run-with-docker-compose) to prepare **WeKnora's own `.env` file**. Set `WEKNORA_VERSION` to `v0.8.3` if you are using that version's images.

#### Docker deployment on one host: add two Compose overrides

If DeerFlow and WeKnora run as separate Compose projects on the same machine, add **one override file to each repository**. The overrides put Gateway and the WeKnora backend on a shared network without editing either base Compose file. Skip this step if Gateway can already reach the WeKnora backend at a separate address.

Create the shared network on the Docker host:

```bash
docker network inspect deerflow-weknora-link >/dev/null 2>&1 ||
  docker network create deerflow-weknora-link
```

**WeKnora:** Create `compose.deerflow.yaml` next to its official `docker-compose.yml`. Keep WeKnora's internal network, and give the `app` service the alias `weknora-api` on the shared network:

```yaml
services:
  app:
    networks:
      WeKnora-network: {}
      deerflow-weknora-link:
        aliases: [weknora-api]

networks:
  deerflow-weknora-link:
    external: true
```

**DeerFlow:** Create `docker-compose.weknora.yaml` under `docker/` in the DeerFlow repository. Keep Gateway's internal network and join the same shared network:

```yaml
services:
  gateway:
    networks:
      deer-flow: {}
      deerflow-weknora-link: {}

networks:
  deerflow-weknora-link:
    external: true
```

In `WeKnora/`, start WeKnora with both Compose files:

```bash
docker compose --env-file .env -f docker-compose.yml -f compose.deerflow.yaml up -d
```

When you restart DeerFlow Gateway in step 3, keep your existing Compose project name, environment file, and base configuration. Add `-f docker/docker-compose.weknora.yaml` at the end of your existing list of `-f` options. With both overrides loaded, Gateway can reach the WeKnora backend at `http://weknora-api:8080`.

After WeKnora starts, sign in to the web UI and switch to the space you want to connect to DeerFlow.

#### Environment variables

Set the following variables in **DeerFlow's deployment `.env`** or Gateway's runtime environment. Create both API keys in the WeKnora space selected above.

| Variable | Value |
| --- | --- |
| `WEKNORA_BASE_URL` | The WeKnora backend's root URL, using a hostname and port reachable from Gateway. `http://weknora-api:8080` requires Gateway and WeKnora's `app` service to share a Docker network, with `weknora-api` as the service alias. For a separate deployment, use its Gateway-reachable backend address and port. |
| `KNOWLEDGE_PLATFORM_DATABASE_URL` | The PostgreSQL connection string for the extension's connection and access policies. Keep `${DATABASE_URL}` to reuse DeerFlow's database, or provide the connection string for a separate PostgreSQL database. This comes from the DeerFlow-side database deployment. |
| `WEKNORA_TENANT_ID` | In WeKnora, go to **Settings → Space Information** and copy the current space's numeric **Space ID**. |
| `WEKNORA_USER_KEY` | As the space owner, go to **Settings → Publishing Integrations → API Integration → API Keys**. Create a key with capability-based access, grant **Search Knowledge Bases**, and select the knowledge bases DeerFlow needs to read. |
| `WEKNORA_ADMIN_KEY` | If you need management, create a separate key on the same page with the full-access permission for management. Leave it blank for browsing and retrieval only. |

```dotenv
WEKNORA_BASE_URL=http://weknora-api:8080
KNOWLEDGE_PLATFORM_DATABASE_URL=${DATABASE_URL}
WEKNORA_TENANT_ID=your-weknora-tenant-id
WEKNORA_USER_KEY=your-weknora-user-key
WEKNORA_ADMIN_KEY=your-weknora-admin-key
```

#### Plugin configuration

Merge the following fragment into DeerFlow's `config.yaml`. Use the existing `knowledge-suite` entry created by installation and merge the `knowledge_base` and `tools` sections. For browsing and retrieval only, set `management_enabled` to `false` and leave the management key blank.

```yaml
# Example fragment. Keep the other existing plugin entries and chat settings.
# On a migration, first disable the four legacy plugins while retaining their
# configuration. Copy only the old weknora config mapping under retrieval.
plugins:
  - name: knowledge-suite
    package: deerflow-extension-knowledge-suite
    use: deerflow_extension_knowledge_suite:install
    enabled: true
    required: true
    config:
      # An explicit opt-in; still subject to host roles, PostgreSQL per-connection
      # settings, and separate WeKnora read/management credentials.
      management_enabled: true
      retrieval:
        use_platform_catalog: true
        match_count: 8
        # Omit this setting or set it to false to turn reranking off.
        rerank: true

# Keep your existing knowledge_base entry, or ensure at least these keys:
knowledge_base:
  enabled: true
  scope_selection_enabled: true

# Merge this entry with existing tools; don't add a second knowledge_search.
tools:
  - name: knowledge_search
    group: knowledge
    use: deerflow.knowledge.tools:knowledge_search_tool
    provider: weknora
```

If your deployment already has a working connection, keep its existing configuration. For a first deployment without the table or connection, use `install.sh --init-db-only` to create the table and register the connection as described in the [PostgreSQL guide](deerflow_extension_knowledge_suite/platform/migrations/postgresql.md#2-initialize-the-schema-and-register-the-connection). The extension itself is already installed in step 1.

### 3. Restart Gateway

For Docker, keep your existing Compose project, environment file, and Compose files. Use `up -d --build --no-deps gateway` as the subcommand so the Gateway image includes the newly installed extension. If you run Gateway directly, restart it as usual.

After startup, open **Extensions → Knowledge Center** and check that your WeKnora knowledge bases are visible.

## Migrating from the legacy extensions

1. Back up the target `config.yaml` and record the old `weknora` plugin's `config`. Disable the old `knowledge-center`, `knowledge-platform`, `knowledge-management`, and `weknora` plugins.
2. Run the extension installation command above. Use the [plugin configuration example](#plugin-configuration) to **merge** settings rather than replacing the whole file. Move the **contents** of the old `weknora.config` into the new entry's `config.retrieval` unchanged, including the result count, any legacy `spaces` configuration, and existing reranking settings. If `retrieval` is omitted, the extension defaults to the PostgreSQL-backed platform catalog. Do not combine legacy `spaces` with `use_platform_catalog: true`.
3. If you already have management authorization and need uploads, model management, or retrieval settings, explicitly set `management_enabled: true`. This does not replace the host administrator role, the two existing plugin permission namespaces, the database's per-connection management setting, or management credentials. With management disabled, the Knowledge Center hides these controls and the corresponding API endpoints do not make upstream management calls. The existing platform policy API is still governed by its original permissions.
4. Keep the existing chat settings for `knowledge_search`, `provider: weknora`, and `knowledge_base.scope_selection_enabled`. If those entries are missing, merge the example's `knowledge_base` and `tools` sections without duplicating a tool name. Restart Gateway on the target deployment after configuration.
5. In **Extensions → Knowledge Center**, check knowledge bases, document chunks, and graphs. In chat, use **Knowledge Base Scope** to try all authorized knowledge bases, a specific knowledge base or document, and retrieval disabled. Set `retrieval.rerank: true` to enable reranking using the connection and space already registered in PostgreSQL. WeKnora chooses the space's reranking model; if none is configured, results use their normal order. Omit the setting or set it to `false` to disable reranking.

The extension keeps `knowledge-center`, `knowledge-center.v1`, `library`, `/api/extensions/knowledge-platform`, and the existing permission namespaces. You do not need to migrate PostgreSQL state or recreate saved knowledge base or document scopes.

### Updating and rolling back

DeerFlow installs a snapshot of the extension. After updating the local source, run
`make extension-upgrade SOURCE=/absolute/path/to/deerflow-extension-knowledge-suite`.
This does not overwrite the extension configuration. To roll back, run `make extension-disable NAME=knowledge-suite`, restore the relevant settings from backup, re-enable the legacy entries that were previously enabled, and restart the **target** Gateway. Installing, disabling, or rolling back the package does not delete knowledge base data.

Removing the extension with `make extension-remove NAME=knowledge-suite` also preserves the PostgreSQL connection policy. If reinstalling WeKnora changed its space ID or address, update the target DeerFlow `.env` first. Then use [`--init-db --replace-connection` when reinstalling the suite](deerflow_extension_knowledge_suite/platform/migrations/postgresql.md#refresh-a-single-connection-on-reinstall). If the extension is already installed and you only need to refresh the connection, use `--init-db-only --replace-connection` instead. Neither operation drops tables. This procedure manages a single shared WeKnora connection; several administrators and knowledge bases can use the same space.

### Document upload limits in Docker

The per-file upload limit is the lowest of the reverse proxy, extension, and WeKnora limits. This version of the extension accepts up to **50 MiB** per file; older versions without this change still accept **16 MiB**. With DeerFlow's standard Docker Nginx configuration and no rule for this upload route, requests go through the generic `/api/` location, which is subject to [Nginx's default 1 MiB request body limit](https://nginx.org/en/docs/http/ngx_http_core_module.html#client_max_body_size). Above that limit, Nginx returns HTTP 413 before the request reaches the extension or WeKnora.

Edit `docker/nginx/nginx.conf` in the DeerFlow repository. Within `server { … }`, add this rule before the generic `location /api/ { … }` rule. If the route already has a dedicated rule, change only its `client_max_body_size` rather than adding a duplicate. Leave the generic `/api/` limit unchanged; this rule affects only Knowledge Center uploads.

```nginx
location ~ ^/api/extensions/knowledge-platform/spaces/tenant/resources/[A-Za-z0-9_-]+/files$ {
    proxy_pass http://$gateway_upstream;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $forwarded_proto;
    client_max_body_size 50m;
    proxy_request_buffering off;
    proxy_read_timeout 600s;
}
```

After saving, keep your deployment's Compose options (project name, environment file, and Compose files) and use `up -d --no-deps --no-build --force-recreate nginx` as the subcommand. This recreates only the Nginx container so it reloads the template on the host. Then run `docker exec deer-flow-nginx nginx -t` to check its configuration. You do not need to rebuild the Gateway image.

Also check that WeKnora's `MAX_FILE_SIZE_MB` is at least 50. The installer does not change Nginx. If you still run an older version of the extension, raising only the Nginx limit will not let you upload files larger than 16 MiB.

## Design

### One package for the four legacy extensions

DeerFlow's four original knowledge extensions each handle a separate part of the workflow:

| Legacy extension | Responsibility |
| --- | --- |
| [`knowledge-center`](https://github.com/bytedance/deer-flow/tree/main/examples/deerflow-extension-knowledge-center) | Provides the Knowledge Center page. It uses the platform and management APIs to let users select resources, enter documents, and view processing status. |
| [`knowledge-platform`](https://github.com/bytedance/deer-flow/tree/main/examples/deerflow-extension-knowledge-platform) | Manages connections, logical spaces, members, and resource sharing policies that determine who can use each resource. |
| [`knowledge-management`](https://github.com/bytedance/deer-flow/tree/main/examples/deerflow-extension-knowledge-management) | Exposes document entry, upload, status, reprocess, and cancel operations. WeKnora performs the actual processing. |
| [`weknora`](https://github.com/bytedance/deer-flow/tree/main/examples/deerflow-extension-weknora) | Provides read-only chat retrieval and integrates with DeerFlow's knowledge base and document scope picker and citations. |

The split lets each layer evolve independently. To use the same WeKnora space for both Knowledge Center and chat retrieval, operators otherwise need to install the relevant extensions and align their connections, credentials, and permissions. This suite keeps the four responsibilities and connects them to one WeKnora connection through a single installation entry point.

### Shared resources, like DeerFlow skills and models

The suite follows DeerFlow's approach to shared skills and models: administrators prepare and maintain shared resources; users choose what they are allowed to use. Administrators maintain knowledge bases, documents, and retrieval settings in a shared space. Users browse authorized content and choose knowledge bases or documents when they need them in chat.

For example, after an administrator updates a team handbook, users can select its knowledge base in chat and search the indexed content. The administrator manages the shared handbook; each user chooses their own retrieval scope.

### WeKnora requests go through Gateway

The extension connects DeerFlow's UI and chat retrieval to the WeKnora API. Requests first reach DeerFlow Gateway. The extension checks the current user's identity, resource scope, and operation permissions, then selects the appropriate API key, forwards the request, and turns the upstream response into page data or chat citations.

For example, Gateway forwards a file uploaded by an administrator to WeKnora. WeKnora parses and indexes it, and Knowledge Center reads the progress and result through the API. Both UIs use the same WeKnora data: a change saved in one appears in the other on the next read. This works because both UIs **share the same data source**. PostgreSQL stores only connection and access policies.

### Separate WeKnora API keys for reading and management

- **`WEKNORA_USER_KEY` (read):** Grants only the permissions needed for browsing and retrieval. Reading knowledge bases and documents and retrieving in chat use this key, even when the caller is a DeerFlow administrator.
- **`WEKNORA_ADMIN_KEY` (management):** Set only when management is needed. Authorized DeerFlow administrators use it to upload, modify, or delete content and to manage models or retrieval settings. Every management operation still requires DeerFlow authorization, management enabled for both the extension and the connection, and the appropriate permissions on the WeKnora key.

## Verification

- `uv run --project backend --no-sync python scripts/check_extension.py /absolute/path/to/deerflow-extension-knowledge-suite` checks the project, wheel, and packaged UI.
- Run `pytest -q` in a Python environment with a compatible DeerFlow host, the extension, and its development dependencies installed. Tests that reset the schema are skipped unless an isolated environment is explicitly configured.
- For PostgreSQL integration tests, run `uv build --wheel` in this extension directory and prepare `postgres:16` and a compatible local DeerFlow test image containing `uv`, `pytest`, and `/app/backend/.venv/bin/python`. Set `KNOWLEDGE_SUITE_TEST_IMAGE=your-test-image` and run `bash tests/run-isolated.sh /absolute/path/to/the.whl`. The script creates a temporary internal network and a separate database. It does not publish ports or access existing instances.
- For browser module tests, run `node --test tests/browser/*.test.mjs`.

## License

[MIT](LICENSE). This suite incorporates code from DeerFlow extensions and retains their copyright notices.
