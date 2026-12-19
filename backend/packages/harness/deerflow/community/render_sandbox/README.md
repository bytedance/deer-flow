# Render backend

Runs each DeerFlow sandbox as a [Render sandbox](https://render.com/docs/sandboxes):
an isolated VM with its own kernel, created through Render's API, with no daemon
or local virtualization to manage. A cloud-hosted alternative to the
container-based AIO sandbox and the local-virtualization BoxLite backend.

## Configuration

```yaml
sandbox:
  use: deerflow.community.render_sandbox:RenderSandboxProvider
  api_key: $RENDER_API_KEY        # falls back to the RENDER_API_KEY env var
  workspace_id: tea-...           # falls back to the RENDER_WORKSPACE_ID env var
  plan: 1c-2g                     # optional; Render default when omitted
  image: my-image                 # optional; Render base image when omitted
  sandbox_group_id: sbg-...       # optional; workspace default group when omitted
  network_policy: ...             # optional; workspace default policy when omitted
  replicas: 3                     # active + warm sandbox cap per gateway process (default: 3)
  idle_timeout: 600               # warm sandbox idle seconds before terminate; 0 disables
  max_duration: 14400             # sandbox lifetime in seconds (default: 4h); 0 uses Render's default
  environment:                    # exported before every command (and as create-time env)
    PYTHONUNBUFFERED: "1"
```

Install the optional SDK before selecting this provider:

```bash
pip install "deerflow-harness[render]"
```

Instead of `pip install`, you can add `render` to `UV_EXTRAS`, in `.env` for
`make dev`, `make docker-start` and `make up` or as a build arg for your own
image; the next `uv sync` then keeps the SDK, at the version in
`backend/uv.lock`. A non-empty `UV_EXTRAS` replaces the extras detected from
`config.yaml`, so list every extra you need, e.g. `UV_EXTRAS=postgres,render`.

With the `render` extra installed, Starlette's `TestClient` uses `httpx2`,
which the Render SDK depends on, in place of `httpx`. About a dozen Gateway
tests that expect `httpx` exceptions then fail locally (for example in
`test_threads_router.py` and `test_runtime_lifecycle_e2e.py`). CI does not
install the extra, and the production Gateway does not use `TestClient`.

Create the API key in the Render Dashboard under **Account Settings → API Keys**.
A key scoped to sandboxes limits what a prompt-injected agent could do with a
leaked Gateway credential. The workspace ID (`tea-...`) is in the workspace's
settings page.

## Design

The SDK's sandbox client is synchronous, so the adapter calls it directly with
no event-loop bridge. Sandboxes are named deterministically from
`user_id:thread_id`, released into an in-process warm pool after each agent
turn, and reclaimed (after an `echo ok` health check) by the same thread on the
next acquire. A terminal error (the sandbox ended or no longer exists) evicts the
sandbox and the next acquire rebuilds it; other transport errors surface to the
caller. `exec` is never retried, because it is not idempotent. Sandboxes are
created with `wait=False` and awaited with `wait_until_running()`, so a
readiness failure terminates the new sandbox instead of leaking it.

The Render exec API takes neither environment variables nor a timeout, so the
adapter exports the environment and wraps the command in coreutils `timeout`.
A timed-out command keeps its partial output and reports `Exit Code: 124`.
`timeout` signals only the command's process group, so a background process
that leaves the group (`setsid cmd &`) can keep the exec stream open. The
adapter therefore also stops reading the stream 30 seconds after the timeout and
its kill grace have passed, and reports the command as timed out. Commands that
DeerFlow runs without a timeout, such as search and file staging, have no such
bound.

Files move with the SDK's `copy_to`/`copy_from`, which are binary-safe and
create parent directories. `copy_from` has no size limit, so `download_file`
first stages at most `limit + 1` bytes inside the sandbox with `head -c` and
copies only the staged file; the shared download limit still applies to the
bytes received. An append concatenates inside the sandbox, so it does not read
the existing file back over the network.

`glob`, `grep` and `list_dir` use the shared remote shell wrappers
(`remote_search_command`, `remote_list_dir_command`), so missing roots,
truncation and non-LF separators in names behave as on the other remote
providers. Paths stay at `/mnt/user-data`; the provider creates the
`workspace`, `uploads` and `outputs` directories on first boot.

## Scope

This first version runs commands and moves files. It does not yet sync uploads
from the Gateway into the sandbox or mirror outputs back for previews and
downloads; until then, read outputs with `read_file` or `download_file`.

## Live test

```bash
DEER_FLOW_RUN_LIVE_TESTS=1 RENDER_API_KEY=rnd_... RENDER_WORKSPACE_ID=tea-... \
  uv run pytest -m live tests/test_render_sandbox_provider.py::test_integration_real_sandbox -q
```

The test creates one sandbox, exercises exec, files and search, and terminates
it at the end.
