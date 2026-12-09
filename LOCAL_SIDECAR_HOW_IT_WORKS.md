# Local DeerFlow Sidecar: How It Works

This document explains the working DeerFlow setup used as a local sidecar for
AI coding assistants working on Articulated Farm AI. It is developer tooling
only. It does not change product behavior inside the Articulated Farm
application.

## Purpose

The setup combines two repositories:

- `/apps/projects/deer-flow` provides the DeerFlow runtime.
- `/apps/projects/Articulated-Farm-AI` provides a repo-local sidecar overlay in
  `.deerflow/`.

The overlay gives coding assistants a controlled way to ask DeerFlow for
read-only repo analysis using the local twin models.

Phase 1 is intentionally narrow:

- read-only analysis only
- no file edits through DeerFlow
- no bash execution through DeerFlow
- no automatic memory write-back
- only uploaded context files are visible to DeerFlow

## High-Level Architecture

```text
Articulated-Farm-AI/.deerflow/scripts/sidekick.sh
            |
            | infers role + mode, stays quiet by default
            v
Articulated-Farm-AI/.deerflow/scripts/chat.sh
            |
            | uploads files + submits run
            v
   DeerFlow Gateway (127.0.0.1:8001)
            |
            | thread assets, artifacts, model metadata
            v
   DeerFlow LangGraph (127.0.0.1:2024)
            |
            | executes lead_agent run
            v
   DeerFlow model config (/apps/projects/deer-flow/config.yaml)
            |
            | OpenAI-compatible calls
            v
   Local LLM gateway (127.0.0.1:4010)
            |
            +--> local/reap97b-twin
            +--> local/claude35b-twin
```

The DeerFlow UI and nginx front door can still run on port `2026`, but the CLI
bridge does not depend on that path when the host-native backend is available.
It talks directly to Gateway and LangGraph.

## Components

### 1. Local model gateway

The actual models live behind the local OpenAI-compatible endpoint:

- `http://127.0.0.1:4010/v1`

Available twin models:

- `local/reap97b-twin`
- `local/claude35b-twin`

These are reasoning-capable local models. That matters because DeerFlow has to
handle thinking-enabled and thinking-disabled calls correctly.

### 2. DeerFlow model registry

File:

- `/apps/projects/deer-flow/config.yaml`

This file registers the twin models inside DeerFlow as:

- `reap97b-twin`
- `claude35b-twin`

Important design choice:

- They use `deerflow.models.vllm_provider:VllmChatModel`, not generic
  `langchain_openai:ChatOpenAI`.

Why that matters:

- the twin models expose reasoning behavior
- DeerFlow needs provider-level support for thinking toggles
- flash-mode runs need thinking disabled cleanly so the model returns normal
  final content instead of only reasoning traces

The model base URL is not hardcoded. It comes from:

- `DEERFLOW_LOCAL_MODEL_BASE_URL`

Typical values:

- host-native backend: `http://127.0.0.1:4010/v1`
- Docker backend with relay: `http://host.docker.internal:4011/v1`

### 3. DeerFlow Gateway

Gateway is the DeerFlow HTTP API layer. In the working host-native path it runs
on:

- `http://127.0.0.1:8001`

The bridge uses it for:

- health checks
- file uploads
- artifact access
- model metadata

### 4. DeerFlow LangGraph

LangGraph is the execution layer. In the working host-native path it runs on:

- `http://127.0.0.1:2024`

The bridge uses it for:

- creating threads
- executing `lead_agent` runs
- waiting for the final run result

The host-native configuration file is:

- `/apps/projects/deer-flow/backend/langgraph.host.json`

That file exists so LangGraph can be launched from any shell without depending
on the current working directory.

### 5. Repo-local bridge

File:

- `/apps/projects/Articulated-Farm-AI/.deerflow/scripts/chat.sh`

This is the operator entrypoint. It is the script a coding assistant or human
can run to send a request into DeerFlow.

It handles:

- role selection
- mode selection
- canonical context upload
- thread creation
- final response extraction
- printing DeerFlow thread metadata

### 5a. Silent sidekick wrapper

File:

- `/apps/projects/Articulated-Farm-AI/.deerflow/scripts/sidekick.sh`

This is the preferred everyday entrypoint.

It wraps `chat.sh` and makes DeerFlow feel more like a silent sidekick than a
manual sidecar command by:

- inferring `planner`, `executor`, or `reviewer` from the prompt
- inferring a sensible DeerFlow mode
- accepting a quoted prompt plus optional file paths without extra flags
- hiding thread metadata unless verbose output is requested

Use `chat.sh` only when you want exact manual control over the DeerFlow run.

### 6. Optional Docker relay

File:

- `/apps/projects/Articulated-Farm-AI/.deerflow/scripts/local_gateway_relay.py`

This script exposes the loopback-only gateway on a Docker-reachable host port:

- listens on `0.0.0.0:4011`
- forwards to `127.0.0.1:4010`

It exists because containers cannot call the host's loopback interface
directly.

## Why the Host-Native Backend Is the Reliable Path Here

The original Docker path worked for DeerFlow itself, but not reliably for the
local twin models on this machine.

The root issue was network reachability:

- the local model gateway listens on `127.0.0.1:4010`
- DeerFlow Docker containers cannot directly reach the host loopback listener
- `host.docker.internal` resolution alone was not enough

There is a relay available for Docker experiments, and Docker Compose is wired
to support `DEERFLOW_LOCAL_MODEL_BASE_URL`, but the most reliable working path
on this machine is:

- host-native Gateway on `127.0.0.1:8001`
- host-native LangGraph on `127.0.0.1:2024`
- direct model access to `127.0.0.1:4010`

That is why the bridge auto-detects the host-native services first.

## End-to-End Request Flow

When you run a command like this from `/apps/projects/Articulated-Farm-AI`:

```bash
timeout 180 bash .deerflow/scripts/sidekick.sh 'Reply with exactly OK.' --verbose
```

the wrapper first infers the route and then forwards the call into `chat.sh`.

The equivalent low-level bridge call looks like this:

```bash
timeout 180 bash .deerflow/scripts/chat.sh \
  --message 'Reply with exactly OK.' \
  --role reviewer \
  --mode flash \
  --no-canon
```

this is what happens.

### Step 1. The bridge chooses endpoints

`chat.sh` checks whether the host-native backend is alive.

If `http://127.0.0.1:8001/health` succeeds, it uses:

- Gateway: `http://127.0.0.1:8001`
- LangGraph: `http://127.0.0.1:2024`

Otherwise it falls back to:

- `DEERFLOW_URL`, default `http://127.0.0.1:2026`

### Step 2. The bridge maps role to model

The bridge uses explicit per-run model overrides:

- `planner` -> `reap97b-twin`
- `executor` -> `claude35b-twin`
- `reviewer` -> `claude35b-twin`

Why this split exists:

- REAP 97B is used as the planning and long-context synthesis lane
- Claude 35B is used as the execution-analysis and review lane

### Step 3. The bridge maps mode to DeerFlow context flags

Modes are not just labels. They control the DeerFlow runtime context.

- `flash`: thinking off, plan mode off, subagents off
- `standard`: thinking on, plan mode off, subagents off
- `pro`: thinking on, plan mode on, subagents off
- `ultra`: thinking on, plan mode on, subagents on

This lets the caller choose between fast direct answers and more elaborate
agentic runs.

### Step 4. The bridge creates or reuses a thread

If no `--thread` value is passed, the script creates a new LangGraph thread.
That gives DeerFlow a working conversation scope for uploads, run state, and
artifacts.

### Step 5. The bridge uploads repo context

By default, `chat.sh` uploads a canonical context bundle from the Articulated
Farm repo:

- `AGENTS.md`
- `docs/AGENTIC_SYSTEMS.md`
- `memory/project-memory.md`
- `memory/lessons-learned.md`
- `llms.txt`

You can add more repo files with repeated `--file` arguments.

This is important: DeerFlow does not get the whole repository in phase 1. It
only sees what is uploaded to the thread.

### Step 6. The bridge builds the sidecar prompt

The script wraps the user message with sidecar-specific instructions:

- this is developer tooling, not product logic
- phase 1 is read-only
- do not claim edits or repo mutations
- treat uploaded files as authoritative context
- answer in a way that helps a primary coding assistant

It also injects role-specific guidance for planner, executor, or reviewer use.

### Step 7. The bridge submits the DeerFlow run

The bridge calls LangGraph using:

- `POST /threads/{thread_id}/runs/wait`

It targets DeerFlow's `lead_agent`.

This was a deliberate choice. The earlier streaming approach used
`runs/stream`, but for this CLI sidecar the reliable pattern is to wait for the
final run result directly.

### Step 8. DeerFlow resolves the model and runs the agent

During the run, DeerFlow reads the chosen model from `config.yaml`, resolves the
provider, and sends the actual LLM request to the local gateway at the URL from
`DEERFLOW_LOCAL_MODEL_BASE_URL`.

### Step 9. The bridge extracts the final answer

The result parser in `chat.sh` walks DeerFlow's returned messages and extracts:

- normal AI text content first
- text blocks if content is structured
- `reasoning_content` as a fallback if needed

It also emits any DeerFlow-presented file artifacts as URLs.

Finally, the script prints:

- the response body to stdout
- the thread id to stderr
- the chosen role and model to stderr

## Why `VllmChatModel` Was Required

The twin models are not ordinary stateless chat models. They expose reasoning
behavior and react differently depending on whether thinking is enabled.

With a generic OpenAI-compatible wrapper, DeerFlow could reach the endpoint, but
runtime behavior was wrong for this use case. In particular, some calls would
return reasoning traces without usable final content.

Using DeerFlow's `VllmChatModel` solved the integration at the right layer:

- DeerFlow can declare `supports_thinking: true`
- DeerFlow can enable thinking when appropriate
- flash-mode can disable thinking cleanly
- the bridge gets stable final text for quick CLI use

## Files That Matter Most

Inside `/apps/projects/deer-flow`:

- `config.yaml`
  - registers `reap97b-twin` and `claude35b-twin`
  - uses `VllmChatModel`
  - reads `DEERFLOW_LOCAL_MODEL_BASE_URL`

- `backend/langgraph.host.json`
  - absolute-path host-native LangGraph config

- `docker/docker-compose.yaml`
  - Docker runtime wiring
  - passes `DEERFLOW_LOCAL_MODEL_BASE_URL`
  - supports `host.docker.internal:4011/v1` for relay-based experiments

Inside `/apps/projects/Articulated-Farm-AI`:

- `.deerflow/scripts/chat.sh`
  - CLI bridge into DeerFlow

- `.deerflow/scripts/local_gateway_relay.py`
  - TCP relay for Docker-to-host access experiments

- `.deerflow/README.md`
  - operator notes for the sidecar surface

## How to Start the Working Path

### Start host-native Gateway

```bash
PYTHONPATH=/apps/projects/deer-flow/backend \
UV_PROJECT_ENVIRONMENT=/home/founder/.local/share/deerflow-backend-venv \
UV_CACHE_DIR=/home/founder/.cache/deerflow-uv-cache \
DEER_FLOW_HOME=/home/founder/.local/share/deerflow-runtime \
DEER_FLOW_CONFIG_PATH=/apps/projects/deer-flow/config.yaml \
DEER_FLOW_EXTENSIONS_CONFIG_PATH=/apps/projects/deer-flow/extensions_config.json \
DEERFLOW_LOCAL_MODEL_BASE_URL=http://127.0.0.1:4010/v1 \
CI=true \
uv run --python /usr/bin/python3.12 python -m uvicorn app.gateway.app:app \
  --host 127.0.0.1 --port 8001 --workers 1
```

### Start host-native LangGraph

```bash
PYTHONPATH=/apps/projects/deer-flow/backend \
UV_PROJECT_ENVIRONMENT=/home/founder/.local/share/deerflow-backend-venv \
UV_CACHE_DIR=/home/founder/.cache/deerflow-uv-cache \
DEER_FLOW_HOME=/home/founder/.local/share/deerflow-runtime \
DEER_FLOW_CONFIG_PATH=/apps/projects/deer-flow/config.yaml \
DEER_FLOW_EXTENSIONS_CONFIG_PATH=/apps/projects/deer-flow/extensions_config.json \
DEERFLOW_LOCAL_MODEL_BASE_URL=http://127.0.0.1:4010/v1 \
CI=true \
uv run --python /usr/bin/python3.12 langgraph dev \
  --config /apps/projects/deer-flow/backend/langgraph.host.json \
  --no-browser --no-reload --host 127.0.0.1 --port 2024 \
  --n-jobs-per-worker 10
```

### Smoke test from the Articulated Farm repo

```bash
timeout 180 bash .deerflow/scripts/chat.sh \
  --message 'Reply with exactly OK.' \
  --role reviewer \
  --mode flash \
  --no-canon
```

Expected result:

- stdout contains `OK`
- stderr prints a thread id
- stderr prints `Role: reviewer (claude35b-twin)`

## Optional Docker Path

If you want to keep DeerFlow fully containerized while still reaching the local
models, the intended path is:

1. start the relay in the Articulated Farm repo
2. point DeerFlow containers at `http://host.docker.internal:4011/v1`
3. run DeerFlow Docker services

The Compose file is already parameterized for this. It is just not the most
reliable path on this machine right now.

## Current Operational Boundaries

What this setup does well:

- read-only repo analysis
- planning, review, and architecture mapping
- explicit routing between the twin model lanes
- reproducible CLI invocation from the main repo

What it does not do in phase 1:

- direct repo writes through DeerFlow
- unrestricted filesystem access
- automatic execution of shell commands in the repo
- automatic promotion of DeerFlow outputs into repo memory

## In One Sentence

The working setup is a repo-local CLI bridge in Articulated Farm AI that uploads
selected repo context into a host-native DeerFlow backend, which then routes the
request to local twin models through DeerFlow's vLLM-aware model layer and
returns a final advisory response for the primary coding assistant.