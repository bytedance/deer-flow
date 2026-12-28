# Contributing to DeerFlow

Thank you for your interest in contributing to DeerFlow! This guide will help you set up your development environment and understand our development workflow.

## Propose a new extension

1. Open an [Extension proposal](https://github.com/bytedance/deer-flow/issues/new?template=extension-proposal.yml) issue with the use case, proposed design, DeerFlow integration and maintenance plan.
2. Discuss scope and compatibility with the community. If the extension needs a
   reusable host hook, discuss that change as part of the proposal.
3. Develop the package and its tests in an independent repository after the
   discussion. You can request hosting under the [deer-flow organization](https://github.com/deer-flow)
   or host the repository yourself. For organization-hosted extensions, the
   community can help create the repository and set up and maintain its
   integration CI and release workflows through
   [deer-flow-devops](https://github.com/deer-flow/deer-flow-devops).
4. For organization hosting, select **Yes, I would like a repository under
   deer-flow** in the proposal. After confirming scope, package name, license,
   attribution and maintainers, a maintainer adds
   `extension:provision-approved`. The `extension` label is only for
   classification and is not provisioning approval. The separate approval
   label triggers a draft provisioning PR; its review and merge remain a
   maintainer decision. The automatic draft uses the GitHub Issue author as
   the proposed repository maintainer (Maintain access), not the free-text
   maintainer field. Review and correct the proposed logins, roles and
   attribution before merging. Do not add the approval label during routine triage.
5. For organization hosting, after the provisioning PR is merged, Terraform
   creates the repository and
   the seed workflow opens an initialization/import PR. Accept the repository
   invitation and review the imported source, attribution and CI before merge.
   Coordinate the one-time PyPI Trusted Publisher setup with the maintainers
   after initialization is merged and main CI passes.
6. Develop and test the actual extension, review its version change and push
   the matching release tag. Do not publish an empty starter. For
   organization-hosted extensions, DevOps detects matching GitHub Releases and
   published PyPI wheels and opens a draft Registry PR. Self-hosted extensions
   can submit their own Registry PR. Registry compatibility checks verify the
   published wheel, and maintainers review and merge the admission PR before
   the verified release appears in the Marketplace.

For the full workflow and responsibilities, see
[Contribute and Publish Extensions](https://deerflow.tech/en/docs/harness/extensions/contributing)
([Chinese](https://deerflow.tech/zh/docs/harness/extensions/contributing)).

See the [Extension guide](examples/README.md) for the package contract, validation
commands and links to published extensions.

New third-party sandbox providers follow the same default: develop and ship them
as independent packages rather than new `deerflow/community/` directories. You
can configure an external provider today with `sandbox: {use: "pkg.mod:Class"}`
in `config.yaml`. External packages are planned to integrate with the extension
registry and `deer-flow-registry` after the sandbox control plane and
[#9188](https://github.com/bytedance/deer-flow/issues/9188) settle.

## Development Environment Setup

We offer two development environments. **Docker is recommended** for the most consistent and hassle-free experience.

### Option 1: Docker Development (Recommended)

Docker provides a consistent, isolated environment with all dependencies pre-configured. No need to install Node.js, Python, or nginx on your local machine.

#### Prerequisites

- Docker Desktop or Docker Engine
- Docker Compose **v2.24 or newer** (check with `docker compose version`). Both
  Compose files mark their `env_file` entries optional using the long-form
  `path`/`required` syntax; older clients reject it with
  `services.gateway.env_file.0 must be a string`. `make docker-start` verifies the
  version and tells you to upgrade — direct `docker compose` callers get that raw
  message instead.
- pnpm (for caching optimization)

#### Setup Steps

1. **Configure the application**:
   ```bash
   # Copy example configuration
   cp config.example.yaml config.yaml

   # Set your API keys
   export OPENAI_API_KEY="your-key-here"
   # or edit config.yaml directly
   ```

2. **Initialize Docker environment** (first time only):
   ```bash
   make docker-init
   ```
   This pulls the sandbox image that the container sandbox modes run, so the
   first sandbox container does not wait on the download. It is a no-op in
   local sandbox mode (the default), which needs no image.

3. **Start development services**:
   ```bash
   make docker-start
   ```
   `make docker-start` reads `config.yaml` and starts `provisioner` only for provisioner/Kubernetes sandbox mode.

   Prefer this wrapper over invoking Compose yourself: it checks your Compose
   version, creates the missing `.env` files, and exports `DEER_FLOW_ROOT`.

   If you do run Compose directly, run it **from the repository root** and set
   `DEER_FLOW_ROOT` to the absolute path of your checkout. The default command
   starts the local/AIO development stack without Kubernetes; add
   `--profile provisioner` only when you need provisioner/Kubernetes sandbox
   mode. Compose interpolates `DEER_FLOW_ROOT` into host-side paths
   (`DEER_FLOW_HOST_BASE_DIR`, `THREADS_HOST_PATH`) that the AIO and provisioner
   sandbox modes bind-mount; leaving it unset renders them as
   `/backend/.deer-flow`, so those mounts silently miss your checkout instead of
   failing:

   ```bash
   # macOS / Linux
   DEER_FLOW_ROOT="$PWD" docker compose -f docker/docker-compose-dev.yaml up --build
   ```

   ```powershell
   # Windows PowerShell
   $env:DEER_FLOW_ROOT = (Get-Location).Path
   docker compose -f docker/docker-compose-dev.yaml up --build
   ```

   Do not reuse that `-f` path from inside `docker/` — it resolves to
   `docker/docker/docker-compose-dev.yaml` and fails with a file-not-found error.

   All services will start with hot-reload enabled:
   - Frontend changes are automatically reloaded
   - Backend changes trigger automatic restart
   - Gateway-hosted LangGraph-compatible runtime supports hot-reload

4. **Access the application**:
   - Web Interface: http://localhost:2026
   - API Gateway: http://localhost:2026/api/*
   - LangGraph-compatible API: http://localhost:2026/api/langgraph/*

#### Docker Commands

```bash
# Pull the sandbox image used by the container sandbox modes
make docker-init
# Start Docker services (mode-aware, localhost:2026)
make docker-start
# Stop Docker development services
make docker-stop
# View Docker development logs
make docker-logs
# View Docker frontend logs
make docker-logs-frontend
# View Docker gateway logs
make docker-logs-gateway
```

If Docker builds are slow in your network, you can override the default package registries before running `make docker-start`:

```bash
export UV_INDEX_URL=https://pypi.org/simple
export NPM_REGISTRY=https://registry.npmjs.org
```

Keep `UV_INDEX_URL` at `https://pypi.org/simple`: the gateway image installs with `uv sync --locked`, and `uv.lock` is locked to that index, so a mirror makes the build fail with ``The lockfile at `uv.lock` needs to be updated, but `--locked` was provided``.

#### Recommended host resources

Use these as practical starting points for development and review environments:

| Scenario | Starting point | Recommended | Notes |
|---------|-----------|------------|-------|
| `make dev` on one machine | 4 vCPU, 8 GB RAM | 8 vCPU, 16 GB RAM | Best when DeerFlow uses hosted model APIs. |
| `make docker-start` review environment | 4 vCPU, 8 GB RAM | 8 vCPU, 16 GB RAM | Docker image builds and sandbox containers need extra headroom. |
| Shared Linux test server | 8 vCPU, 16 GB RAM | 16 vCPU, 32 GB RAM | Prefer this for heavier multi-agent runs or multiple reviewers. |

`2 vCPU / 4 GB` environments often fail to start reliably or become unresponsive under normal DeerFlow workloads.

#### Linux: Docker daemon permission denied

If `make docker-init`, `make docker-start`, or `make docker-stop` fails on Linux with an error like below, your current user likely does not have permission to access the Docker daemon socket:

```text
unable to get image 'deer-flow-gateway': permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock
```

Recommended fix: add your current user to the `docker` group so Docker commands work without `sudo`.

1. Confirm the `docker` group exists:
   ```bash
   getent group docker
   ```
2. Add your current user to the `docker` group:
   ```bash
   sudo usermod -aG docker $USER
   ```
3. Apply the new group membership. The most reliable option is to log out completely and then log back in. If you want to refresh the current shell session instead, run:
   ```bash
   newgrp docker
   ```
4. Verify Docker access:
   ```bash
   docker ps
   ```
5. Retry the DeerFlow command:
   ```bash
   make docker-stop
   make docker-start
   ```

If `docker ps` still reports a permission error after `usermod`, fully log out and log back in before retrying.

#### Docker Architecture

```
Host Machine
  ↓
Docker Compose (deer-flow-dev)
  ├→ nginx (port 2026) ← Reverse proxy
  ├→ web (port 3000) ← Frontend with hot-reload
  ├→ gateway (port 8001) ← Gateway API + LangGraph-compatible runtime with hot-reload
  └→ provisioner (optional, port 8002) ← Started only in provisioner/K8s sandbox mode
```

**Benefits of Docker Development**:
- ✅ Consistent environment across different machines
- ✅ No need to install Node.js, Python, or nginx locally
- ✅ Isolated dependencies and services
- ✅ Easy cleanup and reset
- ✅ Hot-reload for all services
- ✅ Production-like environment

### Option 2: Local Development

If you prefer to run services directly on your machine:

#### Prerequisites

Check that you have all required tools installed:

```bash
make check
```

Required tools:
- Node.js 22+
- pnpm
- uv (Python package manager)
- nginx

#### Setup Steps

1. **Configure the application** (same as Docker setup above)

2. **Install dependencies** (this also sets up pre-commit hooks):
   ```bash
   make install
   ```

3. **Run development server** (starts all services with nginx):
   ```bash
   make dev
   ```

4. **Access the application**:
   - Web Interface: http://localhost:2026
   - All API requests are automatically proxied through nginx

#### Manual Service Control

If you need to start services individually:

1. **Start backend service**:
   ```bash
   # Terminal 1: Start Gateway API + embedded agent runtime (port 8001)
   cd backend
   make dev

   # Terminal 2: Start Frontend (port 3000)
   cd frontend
   pnpm dev
   ```

2. **Start nginx** (run from the repo root):
   ```bash
   make nginx
   ```

   This runs `scripts/nginx.sh`, which launches nginx in the foreground the same way `scripts/serve.sh` (used by `make dev` / `make start`) does: it pre-creates the `logs/` and `temp/` directories and uses the local dev config at `docker/nginx/nginx.local.conf`.

3. **Access the application**:
   - Web Interface: http://localhost:2026

#### Nginx Configuration

The nginx configuration provides:
- Unified entry point on port 2026
- Rewrites `/api/langgraph/*` to Gateway's LangGraph-compatible API (8001)
- Routes other `/api/*` endpoints to Gateway API (8001)
- Routes non-API requests to Frontend (3000)
- Same-origin API routing; split-origin or port-forwarded browser clients should use the Gateway `GATEWAY_CORS_ORIGINS` allowlist
- SSE/streaming support for real-time agent responses
- Optimized timeouts for long-running operations

## Project Structure

```
deer-flow/
├── config.example.yaml      # Configuration template
├── extensions_config.example.json  # MCP and Skills configuration template
├── Makefile                 # Build and development commands
├── scripts/
│   └── docker.sh           # Docker management script
├── docker/
│   ├── docker-compose-dev.yaml  # Docker Compose configuration
│   └── nginx/
│       ├── nginx.conf      # Nginx config for Docker
│       └── nginx.local.conf # Nginx config for local dev
├── backend/                 # Backend application
│   ├── packages/harness/   # deerflow-harness package (import: deerflow.*)
│   │   └── deerflow/       # Agents, tools, sandbox, MCP, skills, config
│   ├── app/                # FastAPI Gateway + IM channels (import: app.*)
│   │   ├── gateway/        # Gateway API and LangGraph-compatible runtime (port 8001)
│   │   └── channels/       # IM channel integrations
│   ├── docs/               # Backend documentation
│   └── Makefile            # Backend commands
├── frontend/               # Frontend application
│   └── Makefile            # Frontend commands
└── skills/                 # Agent skills
    ├── public/             # Public skills
    └── custom/             # Custom skills
```

## Architecture

```
Browser
  ↓
Nginx (port 2026) ← Unified entry point
  ├→ Frontend (port 3000) ← / (non-API requests)
  └→ Gateway API (port 8001) ← /api/* and /api/langgraph/* (LangGraph-compatible agent interactions)
```

## Development Workflow

1. **Create a feature branch**:
   ```bash
   git checkout -b feature/your-feature-name
   ```

2. **Make your changes** with hot-reload enabled

3. **Format and lint your code** (CI will reject unformatted code):
   ```bash
   # Backend
   cd backend
   make format   # ruff check --fix + ruff format

   # Frontend
   cd frontend
   pnpm format:write   # Prettier
   ```

4. **Test your changes** thoroughly

5. **Commit your changes**:
   ```bash
   git add .
   git commit -m "feat: description of your changes"
   ```

6. **Push and create a Pull Request**:
   ```bash
   git push origin feature/your-feature-name
   ```

Please don't include changes to `CHANGELOG.md` or `CHANGELOG_zh.md` in your
pull request. Maintainers add the changelog entry at merge time: this keeps
the Unreleased section's structure and entry ordering consistent and its
English and Chinese files in sync, and it avoids conflicts with other
in-flight merges, where the Unreleased section changes frequently. If your
PR touches the changelog, a reviewer will ask you to drop that hunk — the
rest of the PR is unaffected.

## AI assistance disclosure

DeerFlow is an AI project and we welcome AI-assisted contributions. To help
reviewers calibrate how closely to read a change, **every pull request must
complete the "AI assistance" section of the
[PR template](.github/pull_request_template.md)**:

- which tool(s) you used (or `none`),
- how you used them, and
- a confirmation that a human has read, understands, and takes responsibility
  for the change.

Please don't delete the section. PRs that ignore it may be asked to fill it in
before review.

## Testing

```bash
# Public skill scripts (from the repository root)
python -m pip install -r tests/skills/requirements.txt
python -m pytest tests/skills -q

# Default backend tests (eight parallel shards matching CI; excludes live, blocking-I/O, bundled-extension and benchmark tests)
cd backend
make test

# Run the same shards sequentially
make test TEST_JOBS=1

# Strict blocking-I/O tests
make test-blocking-io

# Behavior suite of the Bookmarks example
make test-bundled-extensions

# Offline tests for benchmark scripts
make test-benchmark

# Live DeerFlowClient integration tests (explicit opt-in)
# Requires a valid root config.yaml and API credentials.
make test-live

# Frontend unit tests
cd frontend
make test

# Frontend E2E tests (requires Chromium; builds and auto-starts the Next.js production server)
cd frontend
make test-e2e
```

If a host-configured uv package mirror blocks dependencies while running the
config upgrade tests, run `make test-config-version` from the repository root.
That command uses public PyPI for this suite and its subprocesses without
changing the host's uv settings or the normal config upgrade command.

`make test-live` calls real external APIs and may incur API costs or create
local sandboxes, artifacts, and files. It is never run by the default backend
test command or CI. Direct pytest invocations of `tests/test_client_live.py`
must also set `DEER_FLOW_RUN_LIVE_TESTS=1`.

### Report-only backend test impact pilot

PRs that change `backend/app/gateway/routers/suggestions.py` receive a
separate **Backend Test Impact Report (Pilot)** job. This is the first
phase of [#9211](https://github.com/bytedance/deer-flow/issues/9211):
the normal Unit Tests workflow runs exactly as before (all eight
shards when applicable). The report never controls test execution.

Download `backend-test-impact-report` from the Actions run for the
versioned `test-impact.json`, or read its Job Summary. It records the PR
head, analyzed merge commit, changed paths, Grimp reverse import graph,
candidate test files, historical test counts/timings and analysis duration.
The ordinary `pull_request` workflow has read-only permissions, including
for fork PRs; it does not post comments or run privileged workflows.

For the same pilot paths (including the pilot tooling itself), the eight
ordinary backend Unit Tests shards, when applicable, also upload
`backend-unit-junit-<PR-head>-<tested-merge>-shard-<n>-attempt-<n>`
artifacts containing JUnit XML with source paths and outcomes. The
artifacts are retained for 30 days, even when pytest fails; upload failure
is advisory. No captured stdout/stderr is requested. Other PRs and other
workflows are unchanged. A missing/partial artifact, cancelled shard,
different merge SHA or unmatched attempt is not a passing result.
Later analysis can join these results with the impact JSON by exact PR
head and tested merge commit to identify missed confirmed regressions;
a fully green run alone cannot prove coverage.

`pilot_candidate` means the changes fit the narrow experimental scope,
not that the candidate set has been proven complete. Mixed/unvalidated
paths, deleted or renamed pilot modules, unreadable test sources and
affected conftest files produce `full_suite_fallback`; the report can still
show the candidate set for comparison. A tooling-only PR without the pilot
path yields `not_applicable`. All statuses leave CI unchanged.

The graph includes conservative package initialization, test-helper
imports and literal dotted references. Dynamic imports and implicit
pytest fixture relationships require further validation. Estimates use
the committed `backend/.test_durations` baseline, not actual GitHub runner
minutes; missing candidate timings are explicitly listed. Evaluate these
reports against full-suite failures before proposing selective execution.

### Auditing backend tests

Review one behavior across all the suites that exercise it. Start from
the base commit, record the selected pytest IDs, failures, skips and timings,
and keep the same environment for the comparison. Count setup and teardown
when looking for savings. Record existing failures separately.

Read the assertions and fixtures for each test or parameter row. Use these
decisions in the [PR test footprint](.github/pull_request_template.md#test-footprint).

| Decision | When to use it | Evidence to include |
| --- | --- | --- |
| **R** Retain | A distinct input, boundary, side effect or past bug is protected. | Name the check and the regression it catches. |
| **F** Fix | A weak assertion can pass with the wrong result. | Show a faulty result that now fails and a passing control. |
| **C** Consolidate | Several tests exercise the same behavior. | Move each distinct check first. Map the old IDs to the surviving IDs. |
| **D** Delete | An exact duplicate remains covered elsewhere or the behavior was retired. | Identify the surviving assertion and its failure proof, or link the change that removed the contract. |

For example, a helper returning an empty string for an empty list and an HTTP
handler returning that string can protect different boundaries. Keep both when
breaking the handler alone would leave the helper test green.

1. Run the affected suites on both revisions, including the destination of
   moved cases. Compare the actual executed production lines and branch exits
   by file. Investigate every loss, even if the total percentage improved.
2. In a disposable checkout, introduce a targeted fault such as returning
   `"[]"` for an empty list. Check the old and surviving tests fail on the
   intended assertion, then pass with the correct behavior. Keep the case if
   the evidence is inconclusive. A skipped test cannot prove equivalence.
3. Run all non-live backend suites on both revisions. In addition to
   `make test`, run `make test-blocking-io`, `make test-bundled-extensions`
   and `make test-benchmark`. Account for every changed ID and skip, including
   cases added upstream. Update affected `backend/.test_durations` keys and
   preserve unrelated timings.
4. In the PR, report test and support line changes, timing conditions and
   remaining gaps. Have a reviewer verify the mapping before merging.

For the focused comparison in step 1, set `--source` to the module or package
under review. The example below covers message serialization in `deerflow.client`.
Run it from `backend/` on both revisions with the same source and test paths.
Keep both JSON reports outside the checkout.

```bash
report_dir=$(mktemp -d)
PYTHONPATH=. uv run --with coverage python -m coverage run --branch \
  --data-file="$report_dir/.coverage" \
  --source=deerflow.client \
  -m pytest -q tests/test_serialize_message_content.py
uv run --with coverage python -m coverage json --data-file="$report_dir/.coverage" -o "$report_dir/coverage.json"
```

Compare `executed_lines` and `executed_branches` for each file in the reports.
If the behavior crosses package boundaries, repeat the comparison on both
revisions with a broader scope such as
`--source=app,packages/harness/deerflow,packages/extension-api/deerflow_extension_api`.
Run the full suites in step 3 without tracing so instrumentation does not
affect timing assertions.

### PR Regression Checks

Pull requests trigger the following CI workflows:

- **Backend unit tests** — [.github/workflows/backend-unit-tests.yml](.github/workflows/backend-unit-tests.yml) (full shards skipped when the backend scope is unnecessary or the PR qualifies for the documentation-only check below)
- **Bundled extension tests** — [.github/workflows/bundled-extension-tests.yml](.github/workflows/bundled-extension-tests.yml) (triggered by example packages, `backend/packages/**`, `backend/app/gateway/**` and the marked test modules)
- **Frontend unit tests** — [.github/workflows/frontend-unit-tests.yml](.github/workflows/frontend-unit-tests.yml) (run when `frontend/` or a file it reads changes)
- **Frontend E2E tests** — [.github/workflows/e2e-tests.yml](.github/workflows/e2e-tests.yml) (triggered only when `frontend/` files change)

Workflows that skip draft PRs use a separate concurrency group for drafts.
Approval can release a draft run after the PR is ready for review. Keeping
those runs separate prevents a skipped draft from cancelling the ready checks.
New commits to a ready PR still cancel superseded runs.

[scripts/ci_changed_scopes.py](scripts/ci_changed_scopes.py) holds the path rules
for the unit test and lint workflows. Pushes to `main` and changes under
`.github/` run every scope. When a test starts reading a file outside its own
tree, add that path to the script. On every pull request, the
`frontend-scope-reads` lint job flags literal references outside the frontend
scope, including paths based on `import.meta.url`. The backend guard in
`backend/tests/test_ci_changed_scopes.py` flags frontend paths that would skip
the backend suite, including paths built from module-level Python constants.

A PR that changes only explicitly classified documentation (ordinary root
README/changelog/contributor prose, guide and planning Markdown, scoped
repository `AGENTS.md` files, or blog posts and their raster images) can
avoid the eight backend test shards. The existing default-install collection
job runs the focused guidance and contributor-document contracts instead.
Lint, the agent-guidance size and inheritance check, and relevant frontend
build/tests keep their existing scopes. The optimization is not a general
Markdown extension rule: backend contract documents, website guides,
packaged skills, examples, fixtures, executable files or mode/type changes,
and mixed documentation/code changes retain the existing test policy.
Unknown diffs, CI changes, pushes and manual runs cannot use this shortcut.
If a new test consumes an eligible document, update the classifier or the
focused contract checks in the same PR before depending on that document.

The browser E2E and full-stack replay jobs use the official Playwright image,
which includes Chromium and its system libraries. When upgrading the locked
Playwright version, update the image tags in both browser workflows to match.
Each job launches Chromium before running tests; auth recovery tests run only
after that browser readiness check succeeds.
These containers use uv-managed Python instead of the host's Python tool cache,
so the interpreter's OpenSSL libraries match its runtime. Backend dependency
setup also verifies SSL and SQLite imports before launching fixture gateways.

### Test and diagnostics notes

Backend `make test` runs eight duration-balanced shards concurrently (matching CI) and reports
failure if any shard fails. Use `make test TEST_JOBS=1` to run the shards sequentially.
It excludes live external-API, blocking-I/O and bundled-extension coverage.

To try assigning whole files before collection, run `make test TEST_SPLIT=files`
from `backend/` or enable **Assign whole files before pytest collection** in a manual
**Unit Tests** workflow run. Each worker uses the same read-only `.test_durations`
baseline and estimates new files at the median measured file duration. Compare
the slowest shard and the full set of outcomes on the same commit. Push and PR
runs continue to balance individual cases.

The [Maintain backend test durations](.github/workflows/backend-test-durations.yml)
workflow checks `main` every Monday at 03:17 UTC. It measures the suite when
more than 5% of collected cases lack a timing, when no commit has rewritten at
least half of the baseline in 30 days, or when the slowest test step exceeds
the fastest by more than 20% in each of the last three successful **Unit Tests**
push runs on `main`. The comparison excludes setup and queue time.

Scheduled refreshes upload the results as an artifact only. To measure on demand,
run the workflow on upstream `main`. Manual runs also default to an artifact.
Every job checks out the triggering commit. All three samples must pass and match
the independent collection before the workflow computes per-test medians and
estimates the new shard loads. Rerun failed jobs to replace missing samples.
The estimates exclude collection and runner overhead.

To publish, select **Open a draft refresh PR** on a manual run. This option
skips measurement if a refresh PR is already open. If `main` advances during
measurement, publication stops. Start a new run on `main` to measure the new commit.
Only the publication job can write to the repository. It needs permission for
GitHub Actions to create pull requests. The `backend-durations` artifact is
available for seven days and includes `durations.json` and a `report.md` with
the measured commit. If PR creation is disabled, use `durations.json` as
`backend/.test_durations` in a PR against that revision.

Run `cd backend && make test-blocking-io` for strict blocking-I/O checks.
Maintainers can run the real `DeerFlowClient` suite with `cd backend && make test-live`.
This command requires a valid root `config.yaml` and API credentials.
It can incur API costs and create local sandboxes, artifacts, or files.
Direct pytest runs additionally require `DEER_FLOW_RUN_LIVE_TESTS=1`.

The reference example runs its package tests in [Extension Package Check](.github/workflows/extension-package-check.yml).
Bookmarks keeps its behavior tests in `backend/tests/` under
the `bundled_extension` pytest marker. The core shards exclude them so an
optional example cannot fail an unrelated core PR, and a separate CI workflow
runs them when an example, the public extension contract or the bundled tests
change. Run `cd backend && make test-bundled-extensions` to exercise them
locally. Tests that validate a host mechanism — loading, registration, the
public extension API and authorization — stay in the core shards even when an
example package is the payload. The host/extension compatibility checks (an
extension requiring a newer API than the host provides, authorization of
contributed routes) live in `backend/tests/test_extension_host_contracts.py` so
a broken compatibility guarantee fails core CI.

Regression coverage includes Docker sandbox mode detection and provisioner kubeconfig-path handling tests in `backend/tests/`.
Backend blocking-IO diagnostics are available from the repository root with
`make detect-blocking-io`: it statically scans backend business code for
blocking IO that may run on the backend event loop, prints a concise summary,
and writes complete JSON findings to `.deer-flow/blocking-io-findings.json`.
The JSON includes compact review records with `priority`, `location`,
`blocking_call`, `event_loop_exposure`, `reason`, and `code`.
Gateway artifact serving now forces active web content types (`text/html` and XML documents such as `.xml`, `.xhtml`, and `.svg`) to download as attachments instead of inline rendering, reducing XSS risk for generated artifacts.

Frontend route asset budgets can be checked with `cd frontend && pnpm
perf:check`. The command measures `/login` from a normal production build, then
performs a production static-demo build for the fixture-backed workspace routes.
It measures the unique JavaScript and CSS referenced by representative routes
and writes the detailed result to `.next/performance-results.json`.

## Code Style

- **Backend (Python)**: We use `ruff` for linting and formatting. Run `make format` before committing.
- **Frontend (TypeScript)**: We use ESLint and Prettier. Run `pnpm format:write` before committing.
- CI enforces formatting — PRs with unformatted code will fail the lint check.

## Documentation

- [Configuration Guide](backend/docs/CONFIGURATION.md) - Setup and configuration
- [Architecture Overview](docs/ARCHITECTURE.md) - Technical architecture
- [MCP Setup Guide](backend/docs/MCP_SERVER.md) - Model Context Protocol configuration

## Troubleshooting Bundle

For setup, configuration, sandbox, or runtime issues, generate a redacted support
summary before filing:

```bash
make support-bundle
```

The command prints reporter next steps, writes a `*-issue-summary.md` file that
you can paste into the issue, writes a `*-issue-draft.md` file for AI-assisted
issue filing, and writes an optional evidence zip under
`.deer-flow/support-bundles/`. The zip includes toolchain versions, sanitized
`config.yaml` and `extensions_config.json` summaries, enabled tool/skill/MCP
structure, git metadata, and redacted `make doctor` output.

When filing the issue, paste the generated `*-issue-summary.md` into the issue
body. If an AI assistant files the issue, start from `*-issue-draft.md` and
replace every REQUIRED placeholder before filing; the draft intentionally does
not invent reproduction steps, expected behavior, or a problem summary. Attach
the zip only if a maintainer asks for the evidence bundle, or if the summary
alone is not enough to diagnose the issue. Maintainers and AI-assisted triage
should start with `triage.json`, which contains stable signals such as
`config_missing`, `node_version_too_old`, `doctor_failed`, and suggested next
steps. The other JSON files are evidence for follow-up inspection.

It intentionally does **not** include `.env`, raw conversation messages, or the
contents of files in thread workspaces/uploads/outputs. If you need to include a
thread, run `cd backend && uv run python ../scripts/support_bundle.py --thread-id
<thread-id> --include-doctor`; this adds file manifests only. Please still review
the generated zip before attaching it to a public issue.

## Need Help?

- Check existing [Issues](https://github.com/bytedance/deer-flow/issues)
- Read the [Documentation](backend/docs/)
- Ask questions in [Discussions](https://github.com/bytedance/deer-flow/discussions)

## License

By contributing to DeerFlow, you agree that your contributions will be licensed under the [MIT License](./LICENSE).
