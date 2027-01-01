# Configuration Guide

This guide explains how to configure DeerFlow for your environment.

## Prompt overlays

Operators can add instructions around existing system prompts in `config.yaml`.
Empty or omitted extensions preserve the original prompt exactly. The built-in
instructions remain present; extensions do not change tool authorization,
memory admission gates, or runtime limits.

```yaml
lead_prompt_overlay:
  prepend: "Use our organization's terminology in reports."
  append: "Conclude with decisions and unresolved questions."
subagents:
  agents:
    general-purpose:
      prompt_overlay:
        append: "Include evidence for research claims."
    bash:
      prompt_overlay:
        prepend: "Prefer reproducible, non-interactive commands."
memory:
  backend_config:
    prompt_prepend: "Prefer concise summaries of lasting preferences."
    prompt_append: "Preserve explicit corrections without redundant wording."
```

Merge these into existing sections rather than duplicating YAML keys. Extensions
are joined with two newlines around the assembled system text. They are literal:
`{conversation}` and JSON braces are not interpolated. The configuration loader's
existing `$ENV_VAR` resolution still applies to values beginning with `$`.
Use YAML block scalars for multiline instructions.

These are trusted operator instructions, never request/body context or per-user
agent data. Lead extensions apply to the assembled default or custom lead agent;
its SOUL, skills and runtime guidance remain intact. Subagent extensions also
support configured custom subagents and never mutate the shared built-in
registry. Explicit application snapshots remain isolated; subsequent assemblies
use new settings, while already-built graphs retain their prompt.

DeerMem's current `memory_update` chat prompt handles both summary updates and
fact extraction; the historical `FACT_EXTRACTION_PROMPT` constant is not a
separate live extraction call. Its extensions wrap the first system message
after template rendering, leaving memory and conversation data in their original
human message. They also work with `prompts_dir` templates, which must include
a system message when overlays are used. Restart the memory backend/Gateway after
changing its configuration. Other memory backends do not consume these
DeerMem-specific fields. Existing external memory templates remain the mechanism
for complete template replacement; this feature adds no editing endpoint or UI.

## DeepSeek cache accounting

Models configured with `langchain_deepseek:ChatDeepSeek` or
`deerflow.models.patched_deepseek:PatchedChatDeepSeek` retain DeepSeek's native
`usage.prompt_cache_hit_tokens` as `input_token_details.cache_read` when the
standard `prompt_tokens_details.cached_tokens` field is absent or null. An
explicit standard count, including zero, takes precedence. Invalid native
counts are ignored; they do not fail an otherwise successful response.

This applies to synchronous, asynchronous and streaming calls. The existing
lead-agent journal and subagent usage handoff retain that count for per-model
cache-aware cost estimates. Cached tokens are a subset of input tokens, so
normalization never adds them or `prompt_cache_miss_tokens` to the input total.
Responses that already supply the standard field are unchanged. These are
provider-reported usage estimates, not a measurement of money saved by DeerFlow.

## Model request admission

To pace requests per minute (RPM) and optionally limit estimated tokens per
minute (TPM), add this block alongside `name`, `use`, and `model` on each
relevant `models[]` entry.

```yaml
request_admission:
  requests_per_minute: 60
  tokens_per_minute: 100000
  output_reserve_tokens: 0
  group: shared-provider-account
  max_wait_seconds: 300
  max_queue_size: 256
```

`requests_per_minute` is required. Omit `tokens_per_minute` for RPM alone.
Both limits take positive integers. All fields accept `$VAR` environment
references, including decimal integer strings such as `tokens_per_minute: $TPM`.

Calls wait in a bounded FIFO before dispatch. At 60 RPM, admissions are spaced
at least one second apart, even after idle periods. The first call can proceed
immediately. Async waiting is cancellable; a cancelled or expired waiter spends
no admission. Queue overflow and wait expiry fail locally before dispatch.
The deadline covers admission waiting only, not the provider's response time.

With TPM enabled, each attempt reserves its estimated input plus
`output_reserve_tokens` (a non-negative integer, default 0), with a minimum
charge of one token. The head of the queue must fit both budgets. Each
reservation expires 60 seconds after admission, even for failed attempts.
For example, at 1,000 TPM, the second of two 604-token calls must wait until
60 seconds after the first admission. A single estimate over the limit raises
a local `AdmissionError` before queueing. Cache hits spend nothing.
Middleware retries use the new attempt's messages and tools. There is no
adjustment for actual usage.

The factory uses LangChain's offline `count_tokens_approximately` on chat
messages (including system prompts), `tools` and legacy `functions` schemas.
The factory snapshots message content and schemas before estimating each
attempt. Queued requests and lazy streams send the same snapshot.
The estimate uses roughly four characters per token and a fixed cost for
images, with a text-length fallback for unsupported schemas. Provider
formatting, media, language and generated output can change actual usage.
Leave headroom and set the output reserve to match the calls you expect.
The reserve does not cap generation.

An explicit `group` shares the budget across model profiles using the same
provider quota. Omit it for a separate budget per configured model name.
All profiles in a group must have identical settings. The limiter is shared by
factory-created model instances across threads and event loops, including
lead agents, subagents and auxiliary models using the standard LangChain
BaseChatModel invoke/stream hooks. Restart the Gateway after changing,
disabling or regrouping active policies; conflicting settings fail model
construction instead of resetting a live budget.

When Agent middleware receives HTTP 429 with a valid `Retry-After` (seconds or
HTTP date) or `retry-after-ms` of up to 24 hours, new requests in that admission
group also wait for the provider's cooldown, even if the failed call has no
retries left. A shorter subsequent hint cannot shorten the pause. Already
dispatched calls and independent groups are unaffected. Queue bounds, FIFO,
cancellation and `max_wait_seconds` still apply, so a waiting call can time out
before the cooldown ends. Missing or invalid hints and other statuses do not
pause peers. Calls outside Agent middleware do not publish cooldown feedback.

When enabled, exposed SDK `max_retries` settings are set to zero: SDK retries
would bypass the admission hook. Claude and Codex also set their provider-internal
`retry_max_attempts` to one, regardless of config or caller overrides, and log a
warning when reducing a larger value. Agent middleware retries still work,
including HTTP 529 overloads and Anthropic `overloaded_error`, `api_error` and
`rate_limit_error` events sent after an HTTP 200 stream started, and each new attempt is paced. Calls outside that
middleware no longer get SDK or Claude/Codex wrapper retries.

TPM covers standard sync and async `BaseChatModel` invocation, generation
(per prompt), streaming and LangChain's beta v3 event streams. Custom providers
that bypass these hooks, add payloads after estimation or perform hidden
retries need their own integration. A caller-supplied `rate_limiter` cannot
be combined with `request_admission`.

Budgets are **process-local**. Divide the provider allowance among Gateway
workers/replicas and allow headroom for other applications. Provider token
limits, external consumption, billing failures and permanent errors can still
fail a task. When `llm_call.max_concurrent_calls` is enabled, its slot is
held while the underlying model waits for admission, so use shared groups and
concurrency settings deliberately. Waiting contributes to model-call latency
and remains subject to the enclosing run's timeout. This option is off by
default and does not promise unlimited retries or eventual task completion.

## Config Versioning

`config.example.yaml` contains a `config_version` field that tracks schema changes. When the example version is higher than your local `config.yaml`, the application emits a startup warning:

```
WARNING - Your config.yaml (version 0) is outdated — the latest version is 1.
Run `make config-upgrade` to merge new fields into your config.
```

- **Missing `config_version`** in your config is treated as version 0.
- Run `make config-upgrade` to auto-merge missing fields (your existing values are preserved, a `.bak` backup is created). It upgrades the file the Gateway loads, resolved as in [Configuration Priority](#configuration-priority). It reuses the synced host backend environment (`uv run --no-sync`), so on a Docker-only checkout without `backend/.venv`, run `cd backend && uv sync --locked` first.
- When changing the config schema, bump `config_version` in `config.example.yaml`.

## Configuration Sections

### Follow-up suggestions

```yaml
suggestions:
  enabled: true
```

After a successful reply, the web client can request one editable next
message for the empty composer. It sends the six most recent nonempty,
visible user and assistant messages to the selected chat model. The
request excludes the unsent draft. The composer keeps its usual
placeholder when there is no clear next step.

Set `suggestions.enabled` to `false` to turn off suggestions and reload open
chat pages. Existing `max_suggestions` settings and request counts (`n`) are
ignored. The suggestions endpoint still returns an array with zero or one
entry. The configuration endpoint returns only `enabled`.

### Extensions

MCP servers and skill enabled states live in `extensions_config.json`, separate
from `config.yaml`. Use `mcpServers.<server>.routing` to add soft MCP tool
preference hints for requests that should prefer a specific MCP server or tool.
See [MCP Server Configuration](MCP_SERVER.md#routing-hints) for the schema,
example, and soft-vs-hard routing boundary.

Runtime edits to `extensions_config.json` (the MCP and skills APIs, the web UI,
`DeerFlowClient`, or an editor) are picked up by every Gateway process that reads
the same file: the process cache revalidates the file's path and content
signature on each read, so uvicorn workers and multi-instance Pods sharing one
volume converge without a restart or a per-Pod reload call. A change made through
an API call on one instance is visible to the others on their next request. A
missing, partially written or invalid file keeps the previously loaded configuration
until a complete revision lands, including when it disappears during a reload;
the Gateway logs one warning per such revision.

### Recursion Limits

LangGraph's `recursion_limit` counts super-steps (graph node executions), not
model or tool turns: `create_agent` compiles every middleware hook into its own
node, so one turn costs the model and tools nodes plus one node per
`before_model` / `after_model` hook in the assembled chain.

Lead Agent runs use `lead_agent.max_turns` (default `50`; one turn is one model
call plus the tools it runs). The runtime converts it into super-steps from the
middleware chain the run actually assembled, so built-in, config-declared and
extension middlewares are counted. It also enforces the turn budget at the model
boundary: a looping model stops before starting a model call beyond
`max_turns`, while a final response still runs its exit hooks. The budget
belongs to the run: a Goal continuation is a separate graph invocation on the
same run and spends the same budget, and a new run starts from a fresh one. Set
`lead_agent.max_turns: null` to disable the turn budget.

Precedence:

1. A valid positive `recursion_limit` in the run request is a raw super-step
   override and takes precedence. The Gateway clamps it to
   `max_recursion_limit` (default `1000`).
2. Otherwise Lead Agent runs use the budget resolved from
   `lead_agent.max_turns`. It is operator-owned configuration and is not clamped
   by `max_recursion_limit`; a resolved value above the ceiling logs a warning
   and is honored.
3. When `lead_agent.max_turns` is `null` (or the graph is not a Lead Agent
   graph), the top-level `recursion_limit` (default `100`) is the raw
   super-step fallback. Invalid or non-positive request values fall back to the
   applicable server default.

All fields are read per run, so changes apply to the next request without a
Gateway restart. Unmigrated configs that customize `recursion_limit` or
`max_recursion_limit` and omit `lead_agent.max_turns` load with the turn budget
disabled (`max_turns: null`), matching the v72 upgrade migration, so their raw
limits keep governing until the operator sets `lead_agent.max_turns` explicitly.

A run that reaches its limit ends with status `error` and
`stop_reason: recursion_capped`. Its error message lists up to five outputs it
created but did not present and asks the user to send a message to continue.
An active goal stands down without an evaluator call and stays active.

These settings also apply to IM channel runs. A `recursion_limit` in an IM
channel's `session.config` (for all channels, one channel or one user) takes
precedence. The GitHub channel instead uses `250`, or a higher
`session.config` value, unless the agent sets `github.recursion_limit`.
Scheduled-task launches use `scheduler.recursion_limit` (default `1000`) as a
raw super-step override. Embedded `DeerFlowClient` runs retain their own
defaults and per-call options.

**Upgrade note (behavior change):** every run that sends no explicit
`recursion_limit` now gets the `lead_agent.max_turns` budget (default 50 turns).
The Web UI used to send a hard-coded `1000` super-steps (about 55–60 turns). IM
channels without a channel default and API callers that omitted the field used to get
the top-level `recursion_limit` (default `100`, about 6 turns); they now also run up
to 50 turns. To keep a raw budget for them, set `lead_agent.max_turns: null`.
Runs launched from inside a run (`start_background_task`, batch continuations) resolve
their own budget the same way, and inherit `recursion_limit` only when the parent run
carried an explicit request value.

### Models

Configure the LLM models available to the agent:

```yaml
models:
  - name: gpt-4                    # Internal identifier
    display_name: GPT-4            # Human-readable name
    use: langchain_openai:ChatOpenAI  # LangChain class path
    model: gpt-4                   # Model identifier for API
    api_key: $OPENAI_API_KEY       # API key (use env var)
    max_tokens: 4096               # Max tokens per request
    temperature: 0.7               # Sampling temperature
```

**Supported Providers**:
- OpenAI (`langchain_openai:ChatOpenAI`)
- Anthropic (`deerflow.models.claude_provider:ClaudeChatModel`) — a standard API key is sent as `x-api-key`, and prompt caching is on by default
- DeepSeek (`langchain_deepseek:ChatDeepSeek`)
- Xiaomi MiMo (`deerflow.models.patched_mimo:PatchedChatMiMo`)
- Claude Code OAuth (`deerflow.models.claude_provider:ClaudeChatModel`)
- Codex CLI (`deerflow.models.openai_codex_provider:CodexChatModel`)
- Any LangChain-compatible provider

CLI-backed provider examples:

```yaml
models:
  - name: gpt-5.4
    display_name: GPT-5.4 (Codex CLI)
    use: deerflow.models.openai_codex_provider:CodexChatModel
    model: gpt-5.4
    supports_thinking: true
    supports_reasoning_effort: true

  - name: claude-sonnet-4.6
    display_name: Claude Sonnet 4.6 (Claude Code OAuth)
    use: deerflow.models.claude_provider:ClaudeChatModel
    model: claude-sonnet-4-6
    max_tokens: 4096
    supports_thinking: true
```

**Auth behavior for CLI-backed providers**:
- `CodexChatModel` loads Codex CLI auth from `~/.codex/auth.json`
- The Codex Responses endpoint currently rejects `max_tokens` and `max_output_tokens`, so `CodexChatModel` does not expose a request-level token cap
- Completed Codex refusals are returned as visible assistant text and retained in `additional_kwargs["refusal"]`; a nonblank refusal completes the turn instead of entering empty-response retry and carries `finish_reason: refusal`. The default safety middleware treats it as a refusal termination and suppresses tool calls returned in the same frame. Mixed text and refusal parts keep their order, while blank or malformed refusal parts are ignored. Deployments that set an explicit `safety_finish_reason.detectors` list replace the built-in set, so they need to include `CodexRefusalDetector` to keep this protection
- `ClaudeChatModel` accepts a standard API key (`api_key` or `ANTHROPIC_API_KEY`, sent as `x-api-key`) and `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`, `CLAUDE_CODE_CREDENTIALS_PATH`, or plaintext `~/.claude/.credentials.json`
- A `CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR` handoff is drained on first use and the token is kept for the life of the process, so every `ClaudeChatModel` instance reuses it
- On macOS, DeerFlow does not probe Keychain automatically. Use `scripts/export_claude_code_oauth.py` to export Claude Code auth explicitly when needed

To use OpenAI's `/v1/responses` endpoint with LangChain, keep using `langchain_openai:ChatOpenAI` and set:

```yaml
models:
  - name: gpt-5-responses
    display_name: GPT-5 (Responses API)
    use: langchain_openai:ChatOpenAI
    model: gpt-5
    api_key: $OPENAI_API_KEY
    use_responses_api: true
    output_version: responses/v1
```

DeerFlow sends function tools with `strict: false` on this endpoint unless a tool sets `strict` itself, which is what `/v1/chat/completions` assumes. The Responses API would otherwise apply strict mode, in which a model can write a tool call's arguments without end.

For OpenAI-compatible gateways (for example Novita or OpenRouter), keep using `langchain_openai:ChatOpenAI` and set `base_url`:

> **Note:** for `langchain_openai:ChatOpenAI` the endpoint override key is `base_url` (not `api_base`). If you write `api_base` it is automatically normalized to `base_url`, and unrecognized keys are logged with a warning at model-build time. Some other model classes (e.g. `PatchedChatDeepSeek`) do use `api_base` — match the key to the class you configured.

```yaml
models:
  - name: novita-deepseek-v3.2
    display_name: Novita DeepSeek V3.2
    use: langchain_openai:ChatOpenAI
    model: deepseek/deepseek-v3.2
    api_key: $NOVITA_API_KEY
    base_url: https://api.novita.ai/openai
    supports_thinking: true
    when_thinking_enabled:
      extra_body:
        thinking:
          type: enabled

  - name: minimax-m3
    display_name: MiniMax M3
    use: deerflow.models.patched_minimax:PatchedChatMiniMax
    model: MiniMax-M3
    api_key: $MINIMAX_API_KEY
    base_url: https://api.minimax.io/v1
    max_tokens: 4096
    temperature: 1.0  # MiniMax requires temperature in (0.0, 1.0]
    supports_vision: true

  - name: minimax-m3.1-flash
    display_name: MiniMax M3.1 Flash
    use: deerflow.models.patched_minimax:PatchedChatMiniMax
    model: MiniMax-M3.1-Flash
    api_key: $MINIMAX_API_KEY
    base_url: https://api.minimax.io/v1
    max_tokens: 4096
    temperature: 1.0  # MiniMax requires temperature in (0.0, 1.0]
    supports_vision: true  # Thinking is always on (like M2.7); thinking.type=disabled is rejected

  - name: minimax-m2.7
    display_name: MiniMax M2.7
    use: deerflow.models.patched_minimax:PatchedChatMiniMax
    model: MiniMax-M2.7
    api_key: $MINIMAX_API_KEY
    base_url: https://api.minimax.io/v1
    max_tokens: 4096
    temperature: 1.0  # MiniMax requires temperature in (0.0, 1.0]
    supports_vision: false  # M2.7 is text-only; M3 supports vision

  - name: minimax-m2.7-highspeed
    display_name: MiniMax M2.7 Highspeed
    use: deerflow.models.patched_minimax:PatchedChatMiniMax
    model: MiniMax-M2.7-highspeed
    api_key: $MINIMAX_API_KEY
    base_url: https://api.minimax.io/v1
    max_tokens: 4096
    temperature: 1.0  # MiniMax requires temperature in (0.0, 1.0]
    supports_vision: false  # M2.7 is text-only; M3 supports vision
  - name: openrouter-gemini-2.5-flash
    display_name: Gemini 2.5 Flash (OpenRouter)
    use: langchain_openai:ChatOpenAI
    model: google/gemini-2.5-flash-preview
    api_key: $OPENAI_API_KEY
    base_url: https://openrouter.ai/api/v1

  - name: nvidia-nemotron-3.5-super-vl
    display_name: Nemotron 3.5 Super VL 120B (NVIDIA NIM)
    use: langchain_openai:ChatOpenAI
    model: nvidia/nemotron-3.5-super-vl-120b-a12b
    api_key: $NVIDIA_API_KEY
    base_url: https://integrate.api.nvidia.com/v1
    supports_vision: true
```

If your OpenRouter key lives in a different environment variable name, point `api_key` at that variable explicitly (for example `api_key: $OPENROUTER_API_KEY`).

**Thinking Models**:
Some models support "thinking" mode for complex reasoning:

```yaml
models:
  - name: deepseek-v3
    supports_thinking: true
    when_thinking_enabled:
      extra_body:
        thinking:
          type: enabled
```

#### Provider fallbacks

A model profile may name an ordered list of other configured models to switch
to when its provider stays unavailable:

```yaml
models:
  - name: primary-model
    use: langchain_openai:ChatOpenAI
    model: gpt-4o
    fallbacks: [backup-model]

  - name: backup-model
    use: langchain_openai:ChatOpenAI
    model: gpt-4o-mini
    base_url: https://another-provider.example/v1
```

The chain is resolved once per agent assembly, before the run starts:

- Each entry must name a model in the same `models:` list. Unknown names, the
  model itself and duplicates are rejected or skipped with a warning.
- With `authorization.enabled`, every entry is checked against the caller's
  `model:use` policy. An unauthorized entry is never used as a bypass.
- Each fallback model is built with the run's resolved thinking and
  reasoning-effort request (its own contract normalizes what it cannot honor).
  The primary profile's per-agent sampling overrides are **not** copied: they
  were authored for the primary model and may be invalid on another provider.

At runtime the switch happens only for provider-availability failures: a
transient error that exhausts its retry budget, a burst-rate limit, an empty
response, or an open circuit breaker. Context-overflow, authentication, quota
and generic (often request-shape) errors are deterministic for that request and
never switch models.

A switch is sticky for the rest of the run: once the agent moves to a fallback
it stays there, even if the primary recovers, so a long task does not flap
between providers. The progress is kept in the run's context, not on the
middleware, so two runs that share a cached compiled graph do not inherit each
other's fallback. Each switch emits an `llm_model_fallback` custom stream event
with the model that failed, the selected fallback name and the failure reason;
the run metadata records the resolved chain.

Two limits follow the model that is actually active:

- A fallback that declares a smaller `context_window` re-applies the budget at
  the switch. The outbound request is trimmed to the fallback's window (with its
  `max_tokens` as the output reserve) before the first call to it, instead of
  inheriting the primary's larger allowance.
- Activating a fallback resets the circuit breaker, so the breaker then guards
  the fallback's provider rather than fast-failing the run on the primary's
  outage. If the fallback also trips it, the next call fails fast with the
  circuit message.

The configured model and the model descriptor still name the primary. The
ordered chain appears in the middleware release policy (name, provider, model, a
hash of the provider settings, window and output cap — never a credential
value), so an assembly fingerprint changes when a backup's provider, model or
settings change even without a rename.

#### Models registered through the Web

An administrator can open **Settings → Models → Add model**, select a provider,
and enter its **API Key** and **model ID**. No endpoint, protocol, Python import
path or thinking template is needed. The model ID is not an enum: any nonempty
ID of up to 200 Unicode characters, without control characters, is accepted.
The provider still decides whether that ID exists and is available to the key.
No model discovery or external model directory is queried.

New entries are enabled by default. The server generates an ASCII internal name
(up to 100 characters) from a bounded slug and a random suffix, checking for
collisions while holding the existing catalog lock. Slashes, spaces, Unicode,
long IDs and identical model IDs do not collide or become filesystem paths.
The default display name combines the provider and model ID. The internal name
is immutable in the Web editor; changing a model ID keeps Agent/thread references
stable. Display name, enabled state, context window, output token cap and vision
support remain available under **Advanced settings**. Vision supports an explicit
on/off override or the provider rule; unknown models default to no advertised
vision/thinking/effort and no assumed context window. This conservative metadata
is not a claim that an unknown model lacks those features. A verified `reasoning`
contract can also be supplied by administrator API clients; it is validated by
`ModelConfig` and interpreted by the existing model factory. Managed effort paths
are restricted to request effort parameters (`reasoning_effort`,
`extra_body.reasoning_effort`, `output_config.effort`, `effort`); they cannot address
SDK credentials, endpoints or adapter fields. Operator YAML contracts are unchanged.

Provider routing has one backend owner,
`packages/harness/deerflow/config/managed_model_providers.py`. The admin-only
`GET /api/managed-models/providers` returns IDs, labels and form requirements,
without maintaining another endpoint map in the frontend. The initial presets
are:

| Provider ID | Service / credential scope | Endpoint | Protocol / authentication |
| --- | --- | --- | --- |
| `openai` | OpenAI API | `https://api.openai.com/v1` | Responses for the GPT-6 IDs below; otherwise Chat Completions / Bearer |
| `anthropic` | Anthropic API | `https://api.anthropic.com` | Native Messages `/v1/messages` / `x-api-key` |
| `deepseek` | DeepSeek API | `https://api.deepseek.com` | Chat Completions / Bearer |
| `qwen-cn` | Alibaba Cloud Bailian / Qwen, China | `https://dashscope.aliyuncs.com/compatible-mode/v1` | Chat Completions / Bearer |
| `doubao` | Volcengine Beijing, ordinary API | `https://ark.cn-beijing.volces.com/api/v3` | Chat Completions / Bearer |
| `doubao-coding` | Volcengine Coding Plan, separate key/plan | `https://ark.cn-beijing.volces.com/api/coding/v3` | Chat Completions / Bearer |
| `byteplus-agent-plan` | BytePlus Agent Plan (Personal & Enterprise), separate key/plan | `https://ark.ap-southeast.bytepluses.com/api/plan/v3` | Chat Completions / Bearer |
| `moonshot-cn` | Moonshot / Kimi, China API | `https://api.moonshot.cn/v1` | Chat Completions / Bearer |
| `zhipu-cn` | Zhipu, China ordinary API | `https://open.bigmodel.cn/api/paas/v4` | Chat Completions / Bearer |
| `zai` | Z.AI, international ordinary API | `https://api.z.ai/api/paas/v4` | Chat Completions / Bearer |
| `minimax` | MiniMax, international API | `https://api.minimax.io/v1` | Chat Completions / Bearer |
| `minimax-cn` | MiniMax, China API | `https://api.minimaxi.com/v1` | Chat Completions / Bearer |
| `minimax-token-plan` | MiniMax Token Plan, international, separate key/plan | `https://api.minimax.io/v1` | Chat Completions / Bearer |
| `minimax-cn-token-plan` | MiniMax Token Plan, China, separate key/plan | `https://api.minimax.cn/v1` | Chat Completions / Bearer |
| `stepfun` | StepFun, ordinary API | `https://api.stepfun.com/v1` | Chat Completions / Bearer |
| `openai-compatible` | Custom OpenAI-compatible, including unauthenticated local endpoints | Administrator-supplied HTTP(S) base URL | Chat Completions / optional key |

Keys for different regions and Coding Plans are not interchangeable. These
presets do not route China keys to international endpoints or infer a Coding
Plan from the model name. Plans/regions without a preset can use the custom
OpenAI-compatible option if their documented protocol is compatible; native
protocols need a verified backend preset or operator YAML configuration.

The StepFun preset uses the existing `PatchedChatStepFun` adapter to capture
`reasoning` / `reasoning_content` in responses and replay reasoning history.
Both connection probes and chat send the documented `max_tokens` output bound.
Model IDs remain free-form; this provider registration does not infer thinking,
vision or context-window capabilities from their names. The preset is for
ordinary API credentials. Step Plan has a separate `/step_plan/v1` endpoint;
use the custom OpenAI-compatible option for that channel. See the official
[OpenAI migration guide](https://platform.stepfun.com/docs/zh/guides/developer/openai)
and [Chat Completions reference](https://platform.stepfun.com/docs/zh/api-reference/chat/chat-completion-create).

Settings → Models → **Fetch and add models** reads the connection's model
catalog without changing configuration. Administrators can reuse an existing
saved connection without exposing its key, search IDs, select visible results,
and test/add the selection. Each selected new model must pass the existing
streaming tool-call probe before it is enabled. Tests can incur provider charges.
Failures are displayed individually; stop/retry preserves successful imports and
deduplicates by provider, endpoint, credential and model ID. Existing disabled
profiles remain disabled. Renaming and enabling/disabling stay in the model editor.

Discovery uses the provider's model-list endpoint (including Anthropic pagination)
and reports unsupported endpoints for manual entry. It follows no redirects and
caps reads at 20 seconds, 2 MiB and 2,000 model IDs/20 pages; truncated catalogs are
marked. IDs do not establish chat/tool capabilities. No background synchronization
or automatic enabling occurs just because a model appears in the catalog.

Chat model pickers search display names, configured names, IDs and provider labels,
with provider filtering and favorites/recent groups. The eight recent selections
are browser-local and user-scoped, and only currently available models appear.
Selecting a model continues to use the existing conversation/account preferences.

The `openai` preset recognizes the exact IDs `gpt-6-astra`, `gpt-6.1-sol`,
`gpt-6.1-terra`, `gpt-6-sol` and `gpt-6-luna`. They use the Responses API
for both the connection probe and chat, including tool calls and tool-result
follow-ups. Astra and GPT-6.1 Sol require thinking, default to `medium`, and
accept `low`, `medium`, `high`, `xhigh` and `max`. The other three also accept
`none`: disabling thinking uses `none`, while enabling it without an explicit
effort uses `medium`. Generic `minimal` maps to `low`. Image input is enabled.
Explicit capability overrides remain supported; routing stays provider-owned.
Unknown IDs, older OpenAI presets and custom endpoints keep their existing
behavior. See OpenAI's [GPT-6 protocol and parameter guide](https://developers.openai.com/api/docs/guides/latest-model).

The `moonshot-cn` preset recognizes the exact IDs `kimi-k3.1-pro` and
`kimi-k3.1-pro-highspeed`. Both require thinking, preserve reasoning history,
and accept top-level `reasoning_effort` values `low`, `high` and `max`, with
`max` as the default. The existing reasoning contract keeps thinking enabled
when a caller requests it off. Unsupported effort values use the default;
these models do not declare aliases for the generic effort vocabulary.

For these two models at the official `https://api.moonshot.cn/v1` endpoint,
`PatchedChatDeepSeek` omits `thinking` and the fixed sampling parameters
`temperature`, `top_p`, `n`, `presence_penalty` and `frequency_penalty` from
the final request, including values supplied through `extra_body`. Moonshot
uses its fixed values (respectively `1.0`, `0.95`, `1`, `0`, `0`). This rule
also applies to explicit YAML profiles using that adapter and endpoint;
Kimi K2.5, unknown model IDs and custom endpoints retain their existing behavior.
Image capability covers base64/data-URL images and provider file IDs, not
public image URLs; DeerFlow's image middleware uses base64. This declaration
does not add video UI support. See the official
[K3.1 quickstart](https://platform.kimi.com/docs/guide/kimi-k3-1-pro-quickstart)
and [model parameter reference](https://platform.kimi.com/docs/api/models-overview).

Endpoint/auth sources used for these presets include the official
[OpenAI SDK](https://github.com/openai/openai-python/blob/main/src/openai/_client.py),
[Anthropic SDK](https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/_client.py),
[DeepSeek API docs](https://api-docs.deepseek.com/),
[Alibaba Model Studio OpenAI compatibility docs](https://www.alibabacloud.com/help/en/model-studio/compatibility-of-openai-with-dashscope)
and official [DashScope SDK](https://pypi.org/project/dashscope/),
[Volcengine Ark SDK](https://github.com/volcengine/volcengine-python-sdk/tree/master/volcenginesdkarkruntime),
[Moonshot API docs](https://platform.moonshot.cn/docs/guide/start-using-kimi-api),
[Z.AI SDK](https://pypi.org/project/zai-sdk/) (`zai/_client.py` distinguishes the
China and international endpoints), and
[MiniMax OpenAI API docs](https://platform.minimax.io/docs/api-reference/text-openai-api)
with the official [MiniMax MCP region settings](https://github.com/MiniMax-AI/MiniMax-MCP).
The existing `config.example.yaml` documents Ark Coding Plan and the model-specific
DeepSeek, Kimi, GLM, Anthropic, Doubao and MiniMax parameters. During implementation,
restricted documentation hosts were not reachable; accessible official SDK
source/package metadata and repository examples were checked instead. Vendor
availability and live credentials must be verified separately.

All selected adapters and SDK dependencies are already installed by the locked
harness dependency set (`langchain-openai`, `langchain-anthropic`,
`langchain-deepseek`). Anthropic uses its native SDK. The existing patched
DeepSeek adapter is also used as a Chat Completions adapter where reasoning
history and `max_tokens` must be preserved; this does not select a DeepSeek
endpoint or infer DeepSeek capabilities for those vendors. MiniMax keeps its
existing adapter for reasoning fields and user-message name normalization and
uses its documented `max_tokens` wire parameter. MiniMax defaults to temperature
1.0; Anthropic has a default output budget of 4096 because Messages requires an
output cap. These request defaults are separate from model capability rules.

To add a preset, append a stable ID and verified endpoint, adapter, protocol,
authentication/SDK parameter mapping and required request defaults to `PROVIDERS`.
Add model capability rules only for explicit verified IDs in `_capabilities`;
never use a substring match or enable vision/thinking for an entire vendor.
Keep unknown models conservative. Add an offline real-SDK transport regression
for routing, authentication, streaming, tool choice and token limits, plus
positive and negative capability-rule cases. The frontend discovers the new
entry from `/providers`; it should not gain a routing map.

`PUT /api/managed-models` and `POST /api/managed-models/test` keep their existing
`{config, expected_revision}` envelope. A preset create needs only
`config.provider`, `config.model` and `config.api_key`; omitted `name` and
`display_name` are generated. User capability overrides are optional. Preset
requests reject endpoint fields (even `base_url: null`), `use`, protocol and
other routing overrides. Updates carry the unchanged internal name and current
revision; stale updates return 409. Validation responses do not echo input
objects, keys, headers or provider response bodies.

An omitted API key on edit retains the existing key only for the same provider
and custom endpoint. An empty string explicitly clears it; password masks are
rejected. Preset models require a key to be enabled, so disable the model before
clearing its key. A provider/custom endpoint switch clears the test result in the
Web editor and requires a new key for authenticated presets. The server also
refuses to inherit the old connection's credentials. Unauthenticated custom
endpoints can continue to use no key. Do not send catalog responses back as PUT
payloads: use the editable fields and `expected_revision`, omitting secret status,
source metadata and preset endpoints.

Old `provider: openai-compatible` records retain their names, revisions, encrypted
keys and endpoint semantics. Official HTTPS DeepSeek endpoints (root or `/v1`,
default port) continue to use the legacy DeepSeek adapter. A proxy with a
DeepSeek-like model ID remains a generic custom OpenAI-compatible endpoint.
Reads and startup do not rewrite or migrate the encrypted catalog.

Managed entries are merged after YAML models. YAML names win and conflicts are
shown by the management list; YAML and `$ENV_VAR` references are unchanged.
Disabled entries are omitted from future model lists. Saving changes the catalog
signature, so subsequent requests get a fresh `AppConfig` without a Gateway
restart. Already-returned snapshots, active runs and explicitly injected configs
remain authoritative. The Web editor invalidates both the management query and
`MODELS_QUERY_KEY`, refreshing the existing chat and Agent pickers. Ordinary
users retain the existing model-use authorization; only administrators can
manage the shared catalog. Static/demo mode disables management.

Testing never saves the draft. It constructs the same resolved `ModelConfig`
through `create_chat_model` as chat, with tracing disabled, no SDK retries, a
15-second SDK timeout and a 20-second overall deadline. Optional thinking is
disabled for the short probe. Required-thinking models use automatic tool
selection and a bounded 2048-token budget; ordinary probes use 32 output tokens.
For an unknown third-party preset, automatic selection avoids assuming forced
tool support. Responses are limited to 256 chunks and 16384 accumulated content
and tool-argument characters. The result distinguishes missing keys,
authentication failure, connection failure, absent tool calls and output limits.
An edit can use its saved key only with the current revision and same connection.
A passing probe establishes streaming/tool connectivity, not every agent or
vision/reasoning workflow. Missing preset credentials stop before network access.

Offline tests replace only HTTP transport, using actual LangChain/vendor SDK
serialization. Live tests are opt-in, skipped without credentials and disabled
in CI. To test a preset manually, securely export `MANAGED_MODEL_TEST_API_KEY`,
`MANAGED_MODEL_TEST_PROVIDER` and `MANAGED_MODEL_TEST_MODEL`, then run in `backend/`:

```bash
DEER_FLOW_RUN_LIVE_TESTS=1 uv run --no-sync pytest tests/test_managed_presets_live.py -q
```

These requests may incur provider charges and do not save credentials. Keep the
existing DeepSeek live suite for the legacy custom endpoint and tool-history path.

**Backup and recovery:** keep the entire `$DEER_FLOW_HOME/managed-models/`
directory on persistent storage, including the matched `catalog.enc` and `key`.
Take a consistent backup while writes are paused (or through a filesystem
snapshot); restore the pair together with restrictive filesystem permissions.
Share the same directory across workers/replicas that need the same catalog.
The existing thread/process locks, atomic writes and Fernet encryption remain;
SQL does not replicate these files. Anyone able to read both files can decrypt
the credentials. A missing/wrong key or corrupt catalog fails closed; restore a
matched backup instead of generating a new key or deleting the encrypted file.

#### MindIE XML tool arguments

The MindIE adapter (`deerflow.models.mindie_provider:MindIEChatModel`) parses XML
tool calls before decoding escaped newlines in the remaining reply text. JSON
objects and arrays keep their original escapes during parsing, so `\n` inside a
JSON string becomes a newline through JSON decoding and `\\n` retains a literal
backslash. The existing Python-literal fallback also parses the original value.

Non-JSON raw-string parameters retain the gateway's multiline compatibility:
literal `\n` outside fenced code becomes a real newline, and surrounding
whitespace is trimmed. Escapes inside matching triple-backtick or triple-tilde
fences remain unchanged; an unclosed fence preserves the rest of the reply. This keeps
multi-line file content and commands working. Raw strings cannot distinguish an
intended literal `\n` from a gateway-escaped newline; structured JSON parameters
avoid that ambiguity. Numeric conversion failures and unsafe Python-literal
containers retain the entire original argument rather than rewriting it.

The same behavior applies to synchronous generation, asynchronous generation,
and both synchronous and asynchronous streaming. Tool-enabled streams use
non-streaming generation followed by simulated chunks, even with a
`streaming: true` model default; native no-tool streams carry the fence state
across chunks. Native tool-call arguments remain unchanged.
No additional configuration is required.

#### Gemini via Google's OpenAI-compatible endpoint

When routing Gemini through an OpenAI-compatible proxy (Vertex AI OpenAI compat endpoint, AI Studio, or third-party gateways) with thinking enabled, the API attaches a `thought_signature` to each tool-call object returned in the response.  Every subsequent request that replays those assistant messages **must** echo those signatures back on the tool-call entries or the API returns:

```
HTTP 400 INVALID_ARGUMENT: function call `<tool>` in the N. content block is
missing a `thought_signature`.
```

Standard `langchain_openai:ChatOpenAI` silently drops `thought_signature` when parsing responses and serialising messages.  Use `deerflow.models.patched_openai:PatchedChatOpenAI` instead — it captures tool-call signatures from both non-streaming and streaming responses (`extra_content.google.thought_signature` on Google's official endpoints as well as top-level `thought_signature` / `thoughtSignature` on third-party proxies) and re-injects them into every outgoing payload:

```yaml
models:
  - name: gemini-3.1-pro-preview
    display_name: Gemini 3.1 Pro (Thinking)
    use: deerflow.models.patched_openai:PatchedChatOpenAI
    model: gemini-3.1-pro-preview
    api_key: $GEMINI_API_KEY
    base_url: https://generativelanguage.googleapis.com/v1beta/openai/
    max_tokens: 16384
    supports_vision: true
    reasoning:
      thinking: required
      dialect: none
      effort:
        values: [minimal, low, medium, high]
```

This example targets Google's official endpoint. Its [OpenAI compatibility API](https://ai.google.dev/gemini-api/docs/openai#thinking) accepts `reasoning_effort`; `extra_body.thinking` becomes an unsupported top-level `thinking` field and causes HTTP 400. Gemini 3.1 Pro cannot disable thinking, so `thinking: required` keeps it enabled even when a caller requests otherwise, while `dialect: none` prevents a provider-specific thinking toggle. Omitting effort uses the model's default.

If you copied the previous example, replace its `supports_thinking`, `when_thinking_enabled`, and `when_thinking_disabled` settings with the `reasoning` block above. Third-party gateways may require different model IDs and reasoning parameters; follow that gateway's documentation instead of reusing Google's profile unchanged.

**MiMo with thinking via OpenAI-compatible API**:

MiMo returns `reasoning_content` on assistant messages in thinking mode. In multi-turn agent conversations with tool calls, subsequent requests must preserve that historical `reasoning_content` on assistant messages or the MiMo API can return HTTP 400. Standard `langchain_openai:ChatOpenAI` drops this provider-specific field, so use `deerflow.models.patched_mimo:PatchedChatMiMo`:

For pay-as-you-go API keys (`sk-...`), use `https://api.xiaomimimo.com/v1`. For Token Plan keys (`tp-...`), use the regional Token Plan Base URL shown in the MiMo console, such as `https://token-plan-cn.xiaomimimo.com/v1`. MiMo documents these key types as separate and non-interchangeable.

`PatchedChatMiMo` is model-id agnostic. Use it for every MiMo thinking model entry you configure, including model entries referenced by `subagents.*.model` overrides (for example `mimo-v2.5-pro`, `mimo-v2.5`, `mimo-v2-pro`, `mimo-v2-omni`, or `mimo-v2-flash`).

```yaml
models:
  - name: mimo-v2.5-pro
    display_name: MiMo V2.5 Pro
    use: deerflow.models.patched_mimo:PatchedChatMiMo
    model: mimo-v2.5-pro
    api_key: $MIMO_API_KEY
    base_url: https://api.xiaomimimo.com/v1
    max_tokens: 8192
    supports_thinking: true
    supports_vision: false
    when_thinking_enabled:
      extra_body:
        thinking:
          type: enabled
    when_thinking_disabled:
      extra_body:
        thinking:
          type: disabled
```

`PatchedChatMiMo` preserves MiMo's `choices[].message.reasoning_content`, streaming `delta.reasoning_content`, and request-history assistant `reasoning_content` fields. It does not reuse the DeepSeek provider.

### RAGFlow Knowledge Retrieval

RAGFlow integration is disabled by default. It adds one read-only Agent tool,
`knowledge_search`. DeerFlow does not persist a copy of dataset or document
metadata; RAGFlow is the sole source of truth. The configured API key is
tenant-scoped. An optional operator-controlled `datasets` list restricts every
Agent on this deployment to the same dataset-ID allowlist; omitting it searches
all datasets visible to that tenant API key. An explicitly empty `datasets: []`
is rejected rather than being treated as tenant-wide access.

```yaml
tool_groups:
  - name: knowledge

tools:
  - name: knowledge_search
    group: knowledge
    use: deerflow.community.ragflow.tools:knowledge_search_tool
    base_url: http://localhost:9380
    api_key: $RAGFLOW_API_KEY
    datasets:
      - 0123456789abcdef0123456789abcdef
      - fedcba9876543210fedcba9876543210
    timeout: 30
    page_size: 8
    similarity_threshold: 0.2
    vector_similarity_weight: 0.3
    top_k: 256
    max_chars_per_chunk: 800
    max_total_chars: 8000
```

The tool is opt-in through the normal `tools:` list. `datasets` is optional but,
when present, must contain at least one ID. If
it contains RAGFlow dataset IDs selected by the deployment operator, DeerFlow
does not validate their existence while loading configuration; on each search
it verifies them with ID-filtered requests. If `datasets` is omitted, each
search paginates through the tenant-visible dataset catalog. Both paths resolve
current names, embedding models, and chunk counts. Empty datasets are ignored;
an empty dataset that has no embedding-model metadata is also skipped with a
server warning. The remaining datasets are grouped by the exact embedding-model
identifier and each group is sent to RAGFlow with a non-empty `dataset_ids`
list. At most four groups are retrieved concurrently. Because raw similarity
scores from different embedding spaces are not globally comparable, DeerFlow
preserves each group's RAGFlow ranking, interleaves equal rank positions, omits
score labels when more than one group is searched, and applies `page_size` as a
single global chunk limit. If any searchable group fails, the whole tool call
fails rather than silently omitting part of the configured scope. A deleted or
inaccessible configured dataset identifies its ordinal entry in
`knowledge_search.datasets` and produces guidance to check `config.yaml`.
Dataset IDs and catalog listing are not exposed to the Agent.

Use an allowlist to narrow the tenant-wide scope; compatible embedding models
are no longer required across selected datasets. `base_url` must not contain
embedded username or password information. For Docker or Kubernetes, it must be
reachable from the Gateway container or Pod; `localhost` refers to that
container or Pod, not the host machine.

This integration is retrieval-only. Dataset creation, uploads, parsing, and
deletion remain in RAGFlow and are not exposed as Agent tools, workspace pages,
or DeerFlow APIs. The authenticated `/api/knowledge/retrieval-catalog` routes
exist only to populate the custom-agent chat selector. The provider-neutral
`knowledge_base` block only gates DeerFlow's knowledge capability and selector;
configure the RAGFlow connection and retrieval defaults on the
`tools[].name: knowledge_search` entry shown above:

```yaml
knowledge_base:
  enabled: true
  scope_selection_enabled: true
```

When enabled, include the `list_knowledge_bases` tool entry shown above if the
model should be able to discover configured dataset names. The frontend uses
`GET /api/features -> knowledge_base` only to gate the custom-agent chat
selector. RAGFlow API keys and dataset UUIDs are never returned to the browser
or model. Do not put RAGFlow-specific connection, allowlist, or retrieval
parameters in `knowledge_base`; they are read only from the provider tool
entry, so different knowledge providers can use their own settings.

### LightRAG Knowledge Retrieval

LightRAG integration is disabled by default. It is an alternative provider for
the same read-only `knowledge_search` tool: an operator picks RAGFlow or
LightRAG by which entry appears in the `tools:` list — the two entries share
one name, and on duplicate names DeerFlow keeps the **first** configured
entry, so configure exactly one. Requires LightRAG v1.4.9 or newer: v1.4.8
introduced the data-retrieval endpoint but returned a pre-envelope response
shape, and the `status`/`data` envelope plus the citation fields consumed
here shipped in v1.4.9. DeerFlow does not persist any index
metadata; LightRAG stays the sole source of truth, and the deployment's
single indexed workspace is always searched.

```yaml
tool_groups:
  - name: knowledge

tools:
  - name: knowledge_search
    group: knowledge
    use: deerflow.community.lightrag.tools:knowledge_search_tool
    base_url: http://localhost:9621
    api_key: $LIGHTRAG_API_KEY
    mode: mix
    timeout: 30
    top_k: 60
    chunk_top_k: 8
    max_chars_per_chunk: 800
    max_total_chars: 8000
```

The tool is opt-in through the normal `tools:` list. Retrieval uses LightRAG's
`POST /query/data` endpoint, which performs no LLM generation and returns
structured entities, relationships, chunks, and references; DeerFlow keeps the
chunks — the document text the selected mode already ranked as relevant — and
formats them as citation-numbered text, dropping the graph objects to stay
compact and keep the citation shape shared with the RAGFlow provider. `mode`
selects the retrieval strategy (`naive`, `local`, `global`, `hybrid`, or
`mix`; default `mix`, matching the LightRAG API's own `QueryRequest` default;
`bypass` is rejected because it skips the index entirely). `top_k` bounds the
entities retrieved in `local` mode or relationships in `global` mode, and the
optional `chunk_top_k` bounds the text chunks retrieved and kept after
reranking; both are capped at 1000 by the LightRAG server. Short queries that
fail LightRAG's minimum-length validation surface the server's readable
message. `max_chars_per_chunk` / `max_total_chars` bound the model-visible
output size. A chunk longer than `max_chars_per_chunk` is reduced to the
verbatim slice that covers the most query terms, marked with `…` on each elided
side, instead of to its head, because LightRAG's default chunk of 1200 tokens is
several times that budget. Without a matching term that fits the budget the head
is kept as before.

`api_key` is optional because LightRAG may run without authentication. Only
omit it for loopback or trusted-network deployments — a network-exposed
LightRAG must have authentication enabled, and then the key is sent as the
`X-API-Key` header and redacted from every model-visible error and from
server logs. Blank values are treated as unauthenticated. `base_url` must not
contain embedded username or password information, and for Docker or
Kubernetes it must be reachable from the Gateway container or Pod.

Internal identifiers (chunk IDs and the response-local reference IDs) are
never exposed to the Agent; citations use the operator-readable `file_path`.
This integration is retrieval-only. Document insertion, indexing, and graph
mutation remain in LightRAG and are not exposed as Agent tools or DeerFlow
APIs.

### Tool Groups

Organize tools into logical groups:

```yaml
tool_groups:
  - name: web          # Web browsing and search
  - name: file:read    # Read-only file operations
  - name: file:write   # Write file operations
  - name: bash         # Shell command execution
```

### Scheduler

The scheduled-task MVP adds a scheduler section to `config.yaml`:

```yaml
scheduler:
  enabled: false
  tool_enabled: false
  multi_instance: false
  poll_interval_seconds: 5
  lease_seconds: 120
  max_concurrent_runs: 3
  max_concurrent_runs_per_user: 2
  queue_timeout_seconds: 3600
  min_once_delay_seconds: 60
  recursion_limit: 1000
```

Notes:

- `enabled: false` keeps background polling off by default.
- `tool_enabled: false` keeps conversation schedule tools off. Set it together with `enabled: true` and restart Gateway to offer `schedule_task` in authorized interactive conversations and `stop_scheduled_task` to every scheduled run of a task, whether a chat or the tasks page created it (see "Create schedules in a conversation" in the README). A run can stop only its own task's schedule. Managing tasks from chat (create, update, resume, pause, delete, trial, notes) is interactive-only: a conversation manages the tasks created in it and, when it is a task's run conversation, that task; scheduled runs get only their own stop. The tools are offered only while this Gateway process's scheduler is running. With `tool_enabled` off, a task's stop condition is still sent to its runs, phrased so the run reports a met rule instead of calling a tool it does not have. Each launch reads `tool_enabled` from the live config, the same value that decides whether the run gets the tool, so the phrasing always matches.
- The tasks page and REST API have parity with conversations for the per-run goal (`goal_objective`), safety cap (`max_runs`, `end_at`) and stop condition (`stop_condition`, stored in its own column and appended to the run message only at launch). Resume computes the next run from now without a catch-up run and refuses a one-time task whose time passed; reactivating a task whose cap is used up returns `409 limits_exhausted` unless the same request (for example the optional Resume body `{"max_runs", "end_at"}`) renews or clears the cap. Goal-check failures neither count toward nor reset the three-miss automatic pause, and changing the goal, instructions or stop condition, or adding a note, starts a new count (Resume keeps it). Creating a task while this Gateway process's poller is not running returns `409 scheduler_not_running`; `/api/features` reports `scheduled_tasks.running`. See `backend/docs/API.md#scheduled-tasks`.
- `multi_instance: true` opts into lease-aware scheduler recovery across Gateway instances. It requires Postgres, `run_ownership.heartbeat_enabled: true`, and `run_events.backend: db`; otherwise startup fails fast. Leave it false for the default single-instance scheduler.
- `max_concurrent_runs` is a shared global execution cap in multi-instance mode. Waiting `queued` rows do not consume capacity; an atomic `queued` → `launching` claim counts `launching`/`running` rows under a Postgres advisory lock so concurrent Pods cannot exceed the cap.
- `max_concurrent_runs_per_user` (default `2`, `0` = off, at most 32) caps how many scheduled runs one task owner may have `launching`/`running` at a time, whatever started them (manual "run now" included). The effective cap is `min(max_concurrent_runs_per_user, max_concurrent_runs)`, so with the defaults one owner holds at most 2 of the 3 global slots and the third stays free for other owners. The check runs in the same atomic claim, under the same database-wide lock, as the global cap, so it holds across workers and Pods. A row rejected by either cap stays `queued`.
- The waiting queue is drained fairly whatever the per-owner cap: eligible rows are ranked within their owner and the drain batch takes every owner's oldest row before any owner's second one, so one owner's backlog cannot push another owner's run out of the batch. Owners already at their cap drop out of the batch before its size limit applies. Same-thread FIFO and the order within one owner (fewest launch attempts, then oldest) are unchanged; with a single owner the order is the same as before.
- `queue_timeout_seconds` limits how long a persisted occurrence may wait for capacity or a reused thread to become available. Expired occurrences are marked `failed`; queued rows otherwise survive Gateway restarts. With the per-owner cap on, an owner whose runs take longer than this can see its waiting runs expire: the run history then reads "Skipped: it waited too long for a free slot", and no chat event or IM notice is sent for it. Keep `queue_timeout_seconds` well above an owner's typical run length.
- A task definition is immutable while an occurrence is `queued`, `launching`, or `running`. This prevents a durable occurrence from mixing its admitted thread with a later prompt or schedule edit. Transitioning a task to paused or deleting it cancels a waiting row; PATCH and resume return a conflict until the active occurrence finishes or is cancelled.
- A manual trigger remains explicit even while the recurring schedule is paused: it may wait in the durable queue and run later, while the task itself stays paused. Transitioning an enabled task to paused still cancels its waiting occurrence atomically.
- Queue admission, PATCH/resume, pause, and delete serialize on the parent task row. Per-thread FIFO spans all active states, so an older `launching` or `running` occurrence blocks a newer queued occurrence on the same reused thread as well as an older `queued` occurrence.
- Multi-instance reconciliation uses the run ownership lease: a live peer run is preserved, an expired lease is atomically taken over before its scheduled row is interrupted, and a stale Pod cannot overwrite a newer Pod's parent-task bookkeeping.
- `recursion_limit` is the raw LangGraph super-step cap for scheduler-launched runs (default 1000). It is passed as an explicit request value, so it overrides `lead_agent.max_turns`, the turn budget interactive runs use by default. Values above `max_recursion_limit` (default 1000) are clamped. This field is read at dispatch, so a YAML edit applies to the next scheduled run without a Gateway restart.
- Poller fields (`enabled`, `multi_instance`, `poll_interval_seconds`, `lease_seconds`, `max_concurrent_runs`, `max_concurrent_runs_per_user`, `queue_timeout_seconds`, `min_once_delay_seconds`) are restart-required; edits need a Gateway restart.
- **Upgrade note (behavior change):** one owner now runs at most 2 scheduled runs at a time by default (before, up to `max_concurrent_runs`). Set `scheduler.max_concurrent_runs_per_user: 0` to restore the old behavior; the drain stays fair to owners either way.
- **Upgrade note:** before upgrading a deployment with `GATEWAY_WORKERS > 1` and `scheduler.enabled: true`, either run the scheduler on exactly one Gateway worker or enable `scheduler.multi_instance: true` with shared Postgres, `run_ownership.heartbeat_enabled: true`, and `run_events.backend: db`. The startup gate now rejects the unsafe combination instead of allowing it to start silently.
- **Upgrade note:** in multi-instance mode, `max_concurrent_runs` is cluster-wide rather than per Pod and counts `launching`/`running` occurrences. Waiting `queued` rows remain outside the execution cap; capacity does not multiply with the replica count.
- **Upgrade note:** `scheduler.multi_instance` and its related scheduler, ownership, and run-event settings are startup-only. Restart all Gateway Pods together after changing them; a ConfigMap update without a coordinated restart leaves the running service on its previous mode.
- Multi-worker deployments (`GATEWAY_WORKERS > 1`) and declared multi-instance deployments (`deployment.multi_instance: true` / `DEER_FLOW_MULTI_INSTANCE=1`, see [Deployment topology](#deployment-topology-multi-instance)) must use the Postgres database backend, enable run ownership heartbeats, set `run_events.backend: db`, and use the Redis stream bridge. SQLite silently ignores row-level locks, while memory and JSONL run-event stores are process-local and cannot enforce singleton delivery receipts across workers; startup rejects these combinations. The process-local agentic browser tool group is incompatible with multiple Gateway workers; keep the Gateway to one worker process while `browser_navigate` is enabled — `GATEWAY_WORKERS=1`, plus `WEB_CONCURRENCY` unset or `1` on launches that pass uvicorn no worker count (`backend/Dockerfile`, `scripts/serve.sh`), where uvicorn takes the process count from it. Browser control also requires the backend `browser` extra (`cd backend && uv sync --extra browser && uv run playwright install chromium`); startup detects enabled browser config and fails fast when Playwright is missing, and `/api/features` reports `browser_control.enabled=false` until the runtime is available.
- Run heartbeats also require a PostgreSQL checkpointer. The Gateway rejects memory and SQLite savers when heartbeats are enabled. A legacy checkpointer override must use the run database and schema. The URL check accepts an omitted default port and reordered query parameters. It still compares host, credentials, database, and connection options.
- The MVP supports thread reuse and fresh-thread-per-run execution modes.
- Create/update accept optional `assistant_id` (`lead_agent` by default, or an existing custom agent for the task owner).
- Create/update accept `once`, `cron`, and `interval`. Interval uses `schedule_spec.every_seconds` (UTC `now + N`, no missed-beat catch-up). N is at least `min_once_delay_seconds` (default 60) and at most 30 days.
- Manual trigger uses the same scheduled-task resource and run lifecycle.
- Scheduled task definitions and task-run history are persisted in the application database.
- With `channel_connections.enabled: true`, the scheduler sends IM notices ("scheduled task updates") to the task owner's connected identities. A delivery worker (same poll cadence as the scheduler) pushes them.
  - **Which apps:** only providers whose channel implements proactive push get notices; today those are WeCom, Feishu/Lark, WeChat, QQ and opt-in DingTalk private chat (`proactive_notifications` in `app/channels/capabilities.py`, also returned by `GET /api/channels/providers`). Other providers get no outbox rows, and unsupported queued rows end as `failed` without retries.
  - **Optional group:** each task may select one additional owner-bound Feishu, QQ or WeCom group through the task form or `notification_group_connection_id` in REST. No group is selected automatically; personal delivery is retained. QQ/WeCom bindings take an owner-chosen group name; Feishu can read names with `im:chat:read`. A new private binding never authorizes an unbound group. [Group setup and delivery](IM_CHANNEL_CONNECTIONS.md#group-notifications).
  - **Events:** `run_completed`, `run_failed`, `run_unmet` (goal missed), `task_paused` (automatic pause after three missed goals), `task_stopped` (paused by the agent because its stop condition was met) and `task_finished` (all `max_runs` done or `end_at` reached).
  - **One message per occurrence:** when one occurrence produces several events, only the first of `task_stopped` > `task_paused` > `task_finished` > `run_failed` > `run_unmet` > `run_completed` is sent, and that message still says how the last run went ("The last run failed." / "didn't meet the goal"). A one-time task sends only its run's outcome, never a separate `task_finished`.
  - **Transactional:** notices are queued by the finalization observer in the same database transaction that records the outcome and are deduplicated per occurrence (or per end time for a task that ends between runs), so an occurrence finalized by crash or lease recovery notifies exactly once. Plain manual "run now" trials and interrupted runs stay silent; a trial that pauses or finishes the task still sends that notice. Occurrences that end without a finished run (launch error, queue timeout, interrupted by a restart) stay silent.
  - **Text:** the task title, what happened, a one-line result (the same run summary the tasks page shows, redacted, only when the agent replied) and "Open DeerFlow → Scheduled tasks for details." Notices carry no task, run or thread IDs, no timestamps and no links: most deployments run on localhost or a LAN, where a link would be dead on the phone that receives it.
  - **Language:** the owner's web UI language (the `locale` user preference, which the web app keeps in sync), else `channel_connections.notification_locale` (`en-US` or `zh-CN`, default `en-US`; startup-scoped). Auth-disabled installs always use the config value.
  - **Delivery:** channel/transport outages park rows without consuming the retry budget, for up to about a day; platform rejections exhaust ~15 minutes of counted retries then settle `failed`. The worker re-checks the binding right before sending: a target the owner has disconnected since enqueue is dropped as `failed`, never pushed.

### Chat history across Gateway restarts

The Gateway stores chat messages and execution traces in the configured
SQLite or PostgreSQL database by default (`run_events.backend: db`). Allow
for these records when planning database storage and backups. Checkpoints
save the agent's working context, which can omit older messages after
compaction.

An explicit `run_events.backend: memory` keeps events in the Gateway process
even with SQLite or PostgreSQL. The same applies when `run_events.backend: db`
uses `database.backend: memory`. The Gateway logs a startup warning in both
cases because a restart discards the events.

If your existing configuration uses memory, export the chats you want to
keep **before restarting**. Set `run_events.backend: db` with
`database.backend: sqlite` or `postgres`, then restart the Gateway.

The Gateway writes new events to the selected store without migrating old
events. If a thread has no messages in the new store, starting a run or
searching the workspace can copy messages from the thread's latest
checkpoint. This cannot recover messages removed by compaction or past
execution traces.

### Run event timestamps

With `run_events.backend: db`, caller-supplied ISO 8601 event timestamps are
normalized to UTC before storage, preserving their instant when SQLite drops
timezone information. Timestamps without an offset are treated as UTC.

**Upgrade note:** Previously stored timestamps are not rewritten. If callers
supplied non-UTC offsets before this fix, existing SQLite `created_at` values
may represent the wrong instant. Upgrading does not correct those values;
the original offset cannot be recovered from the stored timestamp alone.

### Deployment topology (multi-instance)

```yaml
deployment:
  multi_instance: false
```

Notes:

- `GATEWAY_WORKERS` / `WEB_CONCURRENCY` only count the uvicorn workers of one process tree. A Kubernetes Deployment with `replicas > 1` runs one worker per Pod, so every Pod reports a single worker and the multi-worker startup gate stays inert — while each Pod's startup orphan reconciliation still writes the other Pods' lease-less runs off as crashed on every rolling update.
- Set `multi_instance: true` (or export `DEER_FLOW_MULTI_INSTANCE=1`, which lets deploy tooling such as a Helm chart set it from its replica count) on every instance that shares one database. Startup then enforces the same prerequisites as `GATEWAY_WORKERS > 1`: `database.backend: postgres`, `run_events.backend: db`, `run_ownership.heartbeat_enabled: true`, and a Redis stream bridge (`stream_bridge.type: redis` or `DEER_FLOW_STREAM_BRIDGE_REDIS_URL`). It refuses an explicit `sandbox.ownership.type: memory`, process-local browser tools, and `scheduler.enabled: true` without `scheduler.multi_instance: true`.
- With PostgreSQL run heartbeats, use the unified `database` settings for checkpoints. A legacy `checkpointer` override must use the same PostgreSQL URL and schema. The Gateway checks this before it opens the database.
- `DEER_FLOW_MULTI_INSTANCE` treats blank, `0`, `false`, `no` and `off` as "not declared"; any other value declares a multi-instance deployment, so a typo fails closed.
- `GET /health/ready` pings the Redis stream bridge on every probe and answers 503 (`stream_bridge: unreachable`) while Redis is down, so the orchestrator drains that instance instead of routing it runs it cannot publish or stream; the memory bridge reports `not_configured`. When `sandbox.provisioner_url` is set, the body also carries the provisioner's `/health` verdict (`provisioner: ok|unreachable`), which never changes the status code because every instance shares one provisioner. That probe follows the sandbox clients' proxy policy: loopback, private, link-local and cluster-local provisioner addresses bypass `HTTP_PROXY`, external hosts keep the environment's proxy settings.
- `stream_bridge.legacy_end_scan_enabled` defaults to `true` for Redis: when the tail is not END, END publication scans all retained entries, including a normal run's first END. Cost grows with the retained entry count and total payload bytes inside atomic Lua, blocking other Redis clients; `queue_maxsize` bounds entries, not bytes. Stop every old writer and expire or remove every legacy replay buffer before setting this to `false` on all Gateways and restarting them. With `stream_ttl_seconds: 0`, remove those buffers explicitly. Disabled mode detects END only at the tail, so both data and END checks have constant cost relative to retained history; it cannot deduplicate an old mid-stream END. No performance ceiling is implied by the default entry cap.
- `stream_bridge.producer_lease_recovery_enabled` is a restart-required activation gate for recovering a terminal Redis stream whose producer died before publishing END. Keep it `false` during the binary rollout: upgraded writers already publish producer markers, while old writers do not. After every old Gateway has stopped and its runs have drained, set it to `true` on every instance and restart them together. Enabling it while an old worker may still finalize a run can make a new consumer mistake that untracked legacy producer for completed history.
- The declaration also drives the `agent_storage.backend: file` divergence warning, the inbound webhook dedupe warning, the `auth.local.throttle_storage: memory` warning, and the WeChat QR-login guard, which otherwise only look at the worker count.
- Login lockouts are shared through the database: `auth.local.throttle_storage` (startup-only) defaults to `auto`, which keeps the per-IP failed-login counters for `POST /api/v1/auth/login/local` in the `login_throttle` table whenever `database.backend` is `sqlite` or `postgres`, so every instance enforces one `max_login_attempts` limit per client IP and a lockout on one instance holds on all of them. `memory` keeps the historical per-process counter (N instances give an attacker N × `max_login_attempts` guesses; a declared multi-instance deployment logs a warning), and `db` forces the table (it falls back to memory with a warning when the database backend is `memory`, and refuses to start when the configured database's engine is unavailable; `auto` falls back with a warning in that case). `max_login_attempts` and `lockout_seconds` stay live-read.
- IM chat-to-thread bindings are shared through the database too: with `database.backend: sqlite` or `postgres` the `ChannelManager` keeps the `channel_name:chat_id[:topic_id]` → thread mapping of unbound IM conversations in the `channel_thread_bindings` table (migration `0038_channel_thread_bindings`), so a conversation created on one instance continues on the same thread when its next message lands on another. On the first start after upgrading, an existing `{base_dir}/channels/store.json` is imported once — only into an empty table, with `INSERT … ON CONFLICT DO NOTHING` so concurrently starting instances cannot duplicate a binding — and renamed `store.json.migrated`; a populated table leaves the file untouched. `memory` keeps the per-process JSON file.
- With the default DeerMem backend, the declaration also warns when the derived SQLite retrieval index sits inside the shared `storage_path` (the default `{storage_path}/.retrieval`). Set `memory.backend_config.retrieval_index_path` to an instance-local directory (relative values resolve against `storage_path`): SQLite WAL is unsupported on network filesystems, and the index is rebuilt from the Markdown facts at startup and re-synced per user scope after a peer writes. DeerMem's extraction watermark lives in the shared `storage_path` too (`users/{user}/agents/{agent}/.metadata/watermarks.json`), so a thread whose next turn lands on another instance, or on a restarted one, does not send already-extracted turns to the memory LLM again.
- A declared multi-instance deployment that enables a feature storing credentials (`channel_connections.enabled: true`, or an enabled MCP server whose `oauth.grant_type` is `refresh_token`) also needs one shared `DEER_FLOW_CREDENTIALS_KEY`; see [Credentials encryption key](#credentials-encryption-key-deer_flow_credentials_key).
- IM channels: the gate refuses `channels.leader_lease.enabled: false` while a provider other than GitHub is enabled (under `channels.*`, or connectable from the web UI through `channel_connections.<provider>.enabled`), because every instance would otherwise open the platform connection with the same bot credentials. With `auto` (the default) or `true` the instances share each provider's connection through the `channel_leases` table; see [IM channel leader lease](#im-channel-leader-lease-channelsleader_lease).
- Restart-required: the gate runs once at startup. Restart all Gateway instances together after changing it.

#### Local two-Gateway harness

`scripts/dev_multi_instance.sh` (also `make dev-multi`, `make dev-multi-check`, `make dev-multi-down`) runs this topology on one machine, so cross-instance behavior can be checked without a cluster:

- Throwaway `postgres:17-alpine` and `redis:7-alpine` containers (`deerflow-mi-postgres`, `deerflow-mi-redis`) on `127.0.0.1:55432` and `127.0.0.1:56379`, Gateway A on `127.0.0.1:8001` and Gateway B on `127.0.0.1:8011` (8002 stays free for the provisioner). When nginx is installed, `http://localhost:2027` round-robins `/api` over both Gateways, names the Gateway that answered in an `X-DeerFlow-Upstream` response header, and forwards `/` to a frontend on port 3000 if you start one. Ports, container names and images are overridable; see `--help`.
- The generated `config.yaml` is your own `config.yaml` (otherwise `config.example.yaml`; `DEERFLOW_MI_BASE_CONFIG` picks another file) plus `deployment.multi_instance: true`, `database.backend: postgres`, `run_events.backend: db`, `run_ownership.heartbeat_enabled: true` and `stream_bridge.type: redis`. Settings the startup gate refuses are changed and reported: process-local browser tools are removed and an enabled scheduler gets `scheduler.multi_instance: true`. Enabled IM providers under both `channels.*` and the UI-connectable `channel_connections.*` are disabled so the harness never connects your bots unasked; `DEERFLOW_MI_KEEP_CHANNELS=1` keeps them, and the leader lease then gives each platform connection to one Gateway. The `channels.leader_lease` block and connection metadata stay unchanged.
- Everything the pair writes stays in the harness, never in your own deployment: any `checkpointer` section is removed (it would win over `database` for checkpoints and the Store), an explicit `sandbox.ownership` and a Redis `database.checkpoint_cache` point at the harness Redis (ownership timing settings are kept), a DeerMem `storage_path` (either spelling) and `blob_storage.backend_config.root` are dropped so their data lands in the harness home, and a local AIO sandbox gets a `container_prefix` derived from the state dir, so the harness never adopts or reaps sandbox containers it did not start. A non-DeerMem memory backend is used as configured, and the harness says so.
- Both processes share one `DEER_FLOW_HOME`, one copy of `extensions_config.json` (MCP and skill edits never reach your own file), and generated `AUTH_JWT_SECRET`, `DEER_FLOW_INTERNAL_AUTH_TOKEN` and `DEER_FLOW_CREDENTIALS_KEY` values. Each process keeps its own DeerMem `retrieval_index_path`, which the shared config reads from `$DEERFLOW_MI_RETRIEVAL_INDEX_PATH`.
- Gateway B starts only after A answers `/health`. Alembic migrations are serialized by an advisory lock, but the LangGraph checkpointer and store `setup()` that runs next is not, so two cold starts against an empty database could race.
- State lives in `.deer-flow/multi-instance/` (gitignored). `down` stops the Gateways and nginx, removes the containers together with their anonymous data volumes and deletes everything there except `logs/`. Each container is labelled with the state dir that created it, and only that state dir removes it: a harness started from another checkout or `DEERFLOW_MI_STATE_DIR` refuses to start rather than remove them (give it its own `DEERFLOW_MI_*_CONTAINER` names and ports). If `up` fails partway, everything it already started is torn down. Do not run `make dev` or `make stop` alongside the harness: both reclaim port 8001 and this checkout's Gateway processes.

```bash
scripts/dev_multi_instance.sh up             # containers, config, Gateway A, then B, then nginx
scripts/dev_multi_instance.sh check          # automated cross-instance checks (below)
scripts/dev_multi_instance.sh stop b --kill  # SIGKILL B to simulate a crash; `start b` brings it back
scripts/dev_multi_instance.sh logs a -f      # follow Gateway A; also b, nginx, or all (both Gateways and nginx)
scripts/dev_multi_instance.sh down
```

`check` signs in as a throwaway account it creates on first use (on a fresh database it becomes the first admin, which the skill toggle needs; the credentials are in `.deer-flow/multi-instance/check-user.json`) and verifies that:

- `GET /health/ready` reports `ready` and `stream_bridge: ok` on both Gateways;
- B accepts a session issued by A, and both accept the shared internal token while refusing a wrong one;
- a thread created on A is readable on B, and a file uploaded on A is listed on B, which serves identical bytes from `GET /api/threads/{id}/artifacts/{path}`;
- a public skill toggled with `PUT /api/skills/{name}` on A shows the new state on B within 30 s (the toggle is reverted afterwards);
- nginx reaches both Gateways;
- a run created on A can be joined on B and resumed on A from a `Last-Event-ID`. With no model configured the run fails before any LLM call. A provider model requires `check --with-llm`. Each stream read has a time budget that heartbeats do not extend.

Run `scripts/dev_multi_instance.sh up --smoke-model` followed by `scripts/dev_multi_instance.sh check` for two additional checks. Each verifies that A and B reach distinct Gateway processes and explicitly selects the local fixture model. Both skip if the harness has a managed model catalog or cannot confirm the fixture is the only model.

- **Cancellation.** The model blocks a run on A. The check sends an interrupt to B, verifies `interrupted` on both Gateways and a terminal marker in Redis, then compares the SSE replay from B with the stream from A. Smoke mode sets the test run lease to 30 seconds so the owner checks for cancellation every 10 seconds.
- **Agent artifact.** Smoke mode keeps the sandbox provider from the base config. To avoid remote writes, this check runs only when `sandbox.use` explicitly selects the built-in `LocalSandboxProvider` (`local` or a registered class path). In a fresh thread on A, the model calls `write_file` and then `present_files` for a unique text file under `/mnt/user-data/outputs`. After the run succeeds, B reads the run's `run.delivery` receipt and downloads the verified path through the artifacts API. The bytes must match exactly. This check is independent of the upload check and skips with `check --with-llm`.

These still need a manual pass:

- stop B with `stop b --kill` while A has an active run: A's run must not turn `error`;
- change an MCP filesystem server's args on A: B's local-bash allowlist follows;
- edit a skill on A: B's system-prompt skills section changes within 30 s;
- with `DEERFLOW_MI_KEEP_CHANNELS=1` and test bots configured: only one Gateway connects each platform (`GET /api/channels/` reports the same `leader` on both, Telegram logs no `409`, Discord answers once), `stop <leader> --kill` hands each provider to the other Gateway within `lease_seconds + grace_seconds` plus one renewal interval (50 s with the defaults), a plain `stop <leader>` hands them over on the other Gateway's next tick, and credentials saved or a disconnect made with `POST` / `DELETE /api/channels/{provider}/runtime-config` on the non-holder reach the holder within one renewal interval.

### IM channel leader lease (`channels.leader_lease`)

```yaml
channels:
  leader_lease:
    enabled: auto      # auto | true | false
    lease_seconds: 30
    grace_seconds: 10
```

Every IM channel except GitHub connects outbound to its platform (Telegram long polling, Discord / Slack / Feishu / DingTalk WebSockets). With more than one Gateway instance each one would open that connection with the same bot credentials: Telegram rejects the second poller with `409 Conflict`, Discord delivers every message to every session so the user is answered twice, and the per-process `ChannelManager` state (the `/model` cache, GitHub follow-up buffers) diverges. The leader lease arbitrates this: the `channel_leases` table (migration `0042_channel_leases`) holds one row per provider, and only the instance holding a provider's row opens that provider's platform connection. The `ChannelManager`, the message bus and GitHub webhooks keep running on every instance.

- `enabled: auto` (default) follows the multi-process signal: on with `GATEWAY_WORKERS` / `WEB_CONCURRENCY > 1`, `deployment.multi_instance: true` or `DEER_FLOW_MULTI_INSTANCE=1`, off on a single instance, which then never writes lease rows and behaves as before. `true` always turns it on and needs `database.backend: sqlite` or `postgres` (a single instance with `memory` and an arbitrated channel enabled refuses to start); `false` never does, and the multi-process startup gate refuses `false` while an IM channel other than GitHub is enabled.
- `lease_seconds` (≥ 3, default 30) is how long a held lease stays valid without renewal; the holder renews every `lease_seconds // 3` seconds. `grace_seconds` (≥ 0, default 10) is the extra time after expiry before a peer may take the lease, absorbing a slow renewal. Worst-case failover after a crash is `lease_seconds + grace_seconds` plus one renewal interval; a cleanly stopped holder releases its leases, so a peer takes over on its next tick.
- Ownership is decided against the **database clock** inside each SQL statement (an expired lease changes hands only once it has been expired for `grace_seconds`, and every acquisition bumps a fencing `epoch`), so clock skew between hosts cannot hand a provider to two instances. The holder fails closed on its own monotonic clock: when a renewal is rejected, or cannot be confirmed for long enough that the next renewal would come too late, it stops the transport first — at least `grace_seconds` before a peer is allowed to connect.
- Every instance tries to take every free lease of a provider it has enabled, so providers spread across instances by whoever starts first. A holder whose transport fails to start keeps the lease and retries with backoff (up to 5 minutes); a transport that cannot be stopped within its bounded teardown keeps its lease until it expires rather than invite a second connection.
- `GET /api/channels/` reports, per arbitrated provider, `leader` (the holder's instance id, the RunManager worker id `hostname:uuid`) and `leader_here`, and `running` reflects the holder's transport on every instance, so `GET /api/channels/providers` and `POST /api/channels/{provider}/connect` behave the same wherever the load balancer sends them. `POST /api/channels/{name}/restart` on a non-holder answers `success: false` and names the holder. Scheduled-task IM notifications are claimed only by the holder of their provider.
- Runtime channel configuration crosses instances: `POST` / `DELETE /api/channels/{provider}/runtime-config` writes the provider's row in the shared `channel_runtime_configs` table (migration `0044_channel_runtime_configs`, encrypted with [`DEER_FLOW_CREDENTIALS_KEY`](#credentials-encryption-key-deer_flow_credentials_key)) and bumps its `version`. Every instance compares those versions on each renewal tick, so credentials saved or a disconnect made on any instance reach the holder within one renewal interval: it restarts the transport with the new credentials (or starts it, if a start on the old ones had failed), or stops it and releases the lease. A save served by a non-holder answers before the holder has tried the credentials; a failed restart shows as `running: false` and retries with the usual backoff. An instance taking a lease over reads the provider's current config, a disconnect included, before connecting.
- The block is validated on every topology: an unknown key, a non-mapping value, `enabled` outside `auto | true | false`, `lease_seconds < 3` or `grace_seconds < 0` stop startup with the dotted path in the message.
- Restart-required (`channels.leader_lease` in the reload-boundary registry): the gate evaluates it once and `ChannelService` captures it at construction. Change it on every instance and restart them together.
- Known limits: a leader change loses the IM replies in flight on the old holder. The runs themselves continue on the Gateway executing them (channel runs are created with `on_disconnect: continue`) and their thread state is persisted, so the answer stays readable in the web UI, but the transport-local state that would deliver it (a Telegram placeholder message, a Feishu running card, a DingTalk replier) is gone with the old holder; a run executing on the instance that died is recovered as an error like any run of a dead worker.
- A provider redelivery that reaches an instance after the 10-minute inbound dedupe window, or while the shared dedupe store is unavailable, does not run the turn again: IM run requests carry an `Idempotency-Key` derived from the message, so the Gateway returns the run it already admitted. First messages racing on two instances converge on one thread. See [Duplicate and late deliveries](IM_CHANNEL_CONNECTIONS.md#duplicate-and-late-deliveries).

### Credentials encryption key (`DEER_FLOW_CREDENTIALS_KEY`)

DeerFlow encrypts credentials it stores at rest (today: per-connection IM channel credentials in the `channel_credentials` table, the IM bot credentials an admin enters in the web UI, in `channel_runtime_configs`, and the rotating tokens of MCP servers using the OAuth `refresh_token` grant, in `mcp_oauth_tokens` — see [MCP_SERVER.md](MCP_SERVER.md#refresh-token-rotation-across-restarts-and-replicas)) with a deployment key read **only** from the environment — there is no `config.yaml` key, and it is never derived from `AUTH_JWT_SECRET`.

```bash
# Generate a key (urlsafe base64 of 32 random bytes, a Fernet key):
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
export DEER_FLOW_CREDENTIALS_KEY=<key>
```

- **Rotation:** the value may be a comma-separated list. The first key encrypts new values; every listed key decrypts. Prepend the new key (`new,old`), restart, and keep the old key listed until the values it encrypted have been rewritten. Stored values carry a `fernet:v2:` prefix; `fernet:v1:` values written by earlier builds stay readable under the same key.
- **Single instance:** when the variable is unset or blank, the Gateway generates `{DEER_FLOW_HOME}/.credentials_key` (mode `0600`) on first use and reuses it. The file is created exclusively, so uvicorn workers sharing the runtime home converge on one key. It is only created when a feature that stores credentials is enabled.
- **Multi-instance:** instances that do not share a runtime home would each generate their own file and could not decrypt what their peers stored. Startup therefore refuses a declared multi-instance deployment (`deployment.multi_instance: true` / `DEER_FLOW_MULTI_INSTANCE=1`) that enables `channel_connections`, or an MCP server with a `refresh_token` OAuth block, without the variable. Personal MCP OAuth connections are saved at runtime, after that check, so set the variable whenever multi-instance users may get one. Multiple workers of one process tree (`GATEWAY_WORKERS > 1` without the declaration) share the file and are not refused. Deployments that store no credentials keep booting without a key.
- **Malformed keys** (wrong length, standard rather than urlsafe base64, any bad entry in the list) stop startup with an error that never repeats the key material.
- **Backup:** losing the key makes every stored credential unreadable. Unreadable values are treated as missing (logged), never as a crash — Slack, for example, falls back to the deployment bot token, and a bot configured from the web UI reads as not configured until its credentials are saved again. If no key can be loaded at all (an unreadable key file), saving bot credentials from the web UI answers `503` instead of storing them in plaintext.
- **Deployment tooling:** the Helm chart generates the key into its app Secret and preserves it across upgrades; `make up` (`scripts/deploy.sh`) honors a shell or `.env` value and otherwise generates and persists `$DEER_FLOW_HOME/.credentials_key` — the same file the Gateway would generate, so whichever side created it first wins.
- The persisted `.jwt_secret` (used when `AUTH_JWT_SECRET` is unset) is created the same exclusive way, so replicas cold-starting on a shared volume no longer keep different session-signing secrets.

### SQLite commit durability (`database.sqlite_synchronous`)

With `database.backend: sqlite`, application tables, checkpoints and the Store share
one `deerflow.db` in WAL mode. This setting selects when SQLite syncs a commit to disk:

```yaml
database:
  backend: sqlite
  sqlite_synchronous: full   # normal | full, unset by default
```

| Value | After a power loss or an OS crash | Syncs |
| --- | --- | --- |
| unset | Application tables can lose their latest commits. The checkpointer, Store and migrations follow the SQLite build, which is usually `full`. | Mixed |
| `normal` | All of these, including checkpoints, can lose their latest commits. | At WAL checkpoints |
| `full` | Committed data is kept if the disk honors sync requests. | At every commit |

A Gateway crash or `SIGKILL` alone loses no committed data at any level. In WAL mode,
on a disk that honors sync requests, the database also stays consistent after a power
loss. On macOS, a sync does not flush the drive cache, so `full` does not cover a
power loss there.

- The level applies to each connection that writes the database: application tables, startup migrations, the checkpointer and the Store. A legacy `checkpointer` section inherits it, also when that section names another SQLite file. Set `checkpointer.sqlite_synchronous` to use a different level there.
- When the level is set, each connection reads it back, and the Gateway refuses to start if SQLite reports that WAL is not active.
- Keep the database on a local disk. SQLite does not support WAL over a network filesystem, and the check above cannot detect one.
- The skill publication journal always uses `full`.
- Other SQLite files keep their own settings: the DeerMem search index, the task history archive and the sandbox network policy database.
- Restart the Gateway after a change. Until then, its connections can use different levels.

### SQLite schema migrations

Gateway startup and `alembic upgrade head` can check an up-to-date database
while another connection holds the write lock. An upgrade or downgrade to the
current revision also stays read-only when you use its full ID or a unique
prefix. Alembic takes the write lock before resolving relative steps such as
`downgrade -1`.

`alembic current` can read the version alongside a writer. `alembic ensure_version`
only requests the write lock if the version table is missing.

When the schema needs to change, Alembic acquires the write lock and checks
the version table again so it sees any migration that finished while it waited.
It commits all revisions in the command together. Other writers must wait until
it commits or rolls back. `alembic stamp` also takes the write lock, even when
stamping the current revision.

### Agent Storage

Custom agent **definitions** (`config.yaml` + `SOUL.md`) are stored per-user on
local disk by default. This is separate from the `database` backend (which holds
run/thread/event data) and from agent memory.

```yaml
agent_storage:
  backend: file   # file (default) | db
```

- `backend: file` — the historical layout under `{base_dir}/users/{user_id}/agents/`. Single-node by construction: an agent created on one node is not visible to other nodes without a shared mount.
- `backend: db` — one row per agent in the shared SQL persistence layer (a new `agents` table), so every node in a multi-instance deployment sees the same agents. Requires `database.backend` to be `sqlite` or `postgres`; the Gateway **fails fast at startup** if it is `memory` (a per-process database cannot share definitions).
- `agent_storage` is restart-required (the backend is captured at Gateway lifespan startup).
- In a multi-worker Postgres deployment (`GATEWAY_WORKERS > 1`), leaving `agent_storage.backend: file` logs a startup warning — agents written to one node's local disk are invisible to the others, which is exactly the divergence the `db` backend fixes.

Managed subagents also follow this backend selection. With `file`, their directory
must support hard links: creation atomically publishes a fully written temporary
file without replacing an existing name. Workers sharing that directory therefore
return one HTTP 201 and one HTTP 409 for concurrent same-name creates. Other
filesystem errors propagate rather than falling back to an overwrite.
Gateway startup probes hard-link creation once per worker in that directory,
off the event loop, and logs a warning if the probe fails. Startup continues;
use a volume with working hard links or migrate to `backend: db` before creating
managed subagents on an incompatible volume. Probe files are removed afterward.

Migrating an existing install from `file` to `db`:

Run from the repository root using the backend's `uv` environment. The importer
depends on the installed workspace packages; using a system `python` without
an activated backend environment can fail with `ModuleNotFoundError: deerflow`.
Complete the [backend installation](../../CONTRIBUTING.md#option-2-local-development)
first, including the `postgres` extra when applicable. Use the same exported
configuration and runtime selectors as the running Gateway, such as
`DEER_FLOW_CONFIG_PATH` and `DEER_FLOW_HOME`. `--project backend` selects the
environment without changing the working directory, so relative paths keep
their meaning; `--no-sync` preserves installed extras.

```bash
uv run --no-sync --project backend python backend/scripts/migrate_agents_to_db.py --dry-run  # preview without writing
uv run --no-sync --project backend python backend/scripts/migrate_agents_to_db.py            # copy on-disk agents into the db
```

The importer is idempotent (already-present agents are skipped) and leaves the source files untouched, so reverting `agent_storage.backend` to `file` is a clean rollback. Agent *memory* (`memory.json`) is unaffected by this switch.

The importer also preserves existing Windows reserved device names (such as
`nul`) from older POSIX installations. New definitions still reject these
names. With the file backend, setup can edit an existing per-user reserved
definition but cannot create one by shadowing a shared definition.

With `backend: db`, retained legacy files do not block HTTP or `update_agent`
updates to the imported SQL definitions. With `backend: file`, shared legacy
agents still require the user-isolation migration before they can be updated.

### Tools

Configure specific tools available to the agent:

```yaml
tools:
  - name: web_search
    group: web
    use: deerflow.community.tavily.tools:web_search_tool
    max_results: 5
    include_domains:             # Optional: limit search sources to these domains
      - docs.python.org
      - developer.mozilla.org
    exclude_domains: []         # Optional: domains to exclude from search results
    # api_key: $TAVILY_API_KEY  # Optional
```

Tavily search and fetch initialize their HTTPS clients on a worker thread so TLS trust loading does not block other agent runs. A tool cancelled during initialization closes its client before returning without sending a request.

For Tavily, `include_domains` and `exclude_domains` are deployment-only options
read from the `web_search` tool entry and passed directly to `TavilyClient.search`.
For a non-empty `include_domains`, DeerFlow also sends `include_domains_mode: filter`
so Tavily restricts results to those domains rather than merely boosting them.
Either list may be configured independently. Omitted options are not added to the SDK
call; explicit empty lists are forwarded as `[]`, meaning no inclusion restriction
or no excluded domains, respectively. No `include_domains_mode` is sent for an
empty or omitted `include_domains`. These filters compose with `max_results`
and the model's optional `time_range`. The model-visible arguments remain `query`
and `time_range`; the filters do not apply to `web_fetch` or other search providers.

#### Hosted reader URLs

GroundRoute, InfoQuest, Jina, Sofya, SpecStream, Tavily, Unbrowse and the
official Exa API accept absolute HTTP(S) URLs for `web_fetch`. The tool checks
the URL locally before contacting the reader.
Malformed URLs, embedded user credentials, local hostnames such as `localhost`,
known metadata hosts and non-public IP literals return a tool error.
The reader receives an accepted URL exactly as supplied, including encoded paths
and repeated query parameters such as `tag[]=api&tag[]=guides`. The reader
resolves the hostname in its own network.

#### Jina fetch retries

Jina's `web_fetch` keeps one attempt by default. Configure retries on its existing
`tools` entry; model-facing arguments remain unchanged:

```yaml
tools:
  - name: web_fetch
    group: web
    use: deerflow.community.jina_ai.tools:web_fetch_tool
    timeout: 10
    max_chars: 4096             # Output cap in characters; default 4096 (positive integer)
    max_retries: 2              # Additional attempts; default 0 (disabled)
    retry_budget_seconds: 30   # Total request + backoff budget; default 30
```

`max_chars` sets the character cap for extracted Markdown (default `4096`); cut
pages append a truncation note. Invalid values fall back to `4096`. When raw
HTML exhibits dynamic-page signals (JS-only shells, interactive canvases/charts,
or substantive embedded iframes), `web_fetch` also appends a concise escalation
note and attaches structured `deerflow_fetch_signals` metadata without spawning
a browser implicitly.

`max_retries` must be a non-negative integer and `retry_budget_seconds` a finite,
positive number (YAML numbers, not strings or booleans). Invalid values return an
`Error:` without sending a request. The budget applies only when retries are enabled,
starts before HTTP client creation, and covers all attempts and waits. Each HTTP
request timeout is capped by the remaining budget; the outer deadline also bounds
responses that keep delivering data. The existing `timeout` remains Jina's
`X-Timeout` header and the per-request HTTP timeout limit.

HTTP 502/503/504 and HTTPX connection-establishment errors (`ConnectError`,
`ConnectTimeout`) are retryable. HTTP 429 is retried **only** with a valid
`Retry-After` header; missing or malformed hints leave it terminal. HTTP 503
uses the same hints, falling back to local backoff when they are absent or invalid.
Authentication, payment/credit and other statuses remain terminal even with hints;
error-body prose never enables retries. Empty successful responses, read/write
timeouts and arbitrary exceptions are not retried.

When Jina returns a terminal HTTP error, `web_fetch` passes its status code to
the harness for error classification. On HTTP 401, the tool result points to
`JINA_API_KEY` and advises the agent to use another available source or report
the fetch limitation.

`Retry-After` accepts non-negative ASCII integer seconds or an HTTP-date
(including obsolete HTTP date forms); past dates mean a zero server floor.
Signed/fractional delays and non-HTTP dates are invalid. Local backoff ceilings
start at 0.5 seconds, double to 1 and 2, then stay at 4. Each wait caps the local
ceiling by the remaining budget and samples a uniform factor from 0.5 to 1.0.
The actual wait is the greater of that local pacing and the server floor. A
server floor is never reduced by jitter or the 4-second local ceiling. If the
hinted wait equals or exceeds the remaining budget (including enormous valid
integers), the last HTTP status error is returned without another request.
Dates use wall time to compute a delay; requests and waits share one monotonic
deadline. Each attempt uses only its own hint.

Offline mocked regressions cover these policies; they do not establish that
Jina's hosted service always supplies recovery hints. No paid-provider testing
is required to enable this option.
Cancellation propagates during requests and waits. This stops local work; it
cannot cancel work already started by Jina. Enabling retries can send up to `1 + max_retries` upstream requests
and incur additional cost. Successful content and final `Error:` results retain
the existing contract.

#### Jina request admission

On the Jina `web_fetch` tool entry, `request_admission` is omitted/null by default
(disabled). To enable it, supply all three fields as YAML numbers:

```yaml
request_admission:
  max_concurrent_requests: 3
  max_queue_size: 32
  max_wait_seconds: 10
```

These are example values, not recommended or measured optimal limits. Concurrency
must be a positive integer, queue capacity a nonnegative integer (zero rejects
whenever all permits are held), and wait a finite positive number. Booleans,
strings, missing/unknown fields and malformed values return `Error:` before client
creation. The public tool arguments remain unchanged.

Before the first enabled call, omitted/null settings bypass admission and do not
initialize a policy. The first enabled call freezes one policy for the process.
After that, identical and omitted/null settings reuse it, so a live config reload
cannot silently bypass the active cap; conflicts return `restart required`.
Restart to change or disable enabled settings. Lead/subagents, client instances,
threads and event loops share the enabled budget. Each worker process or replica
has its own budget; this is neither a distributed quota nor a per-user/account
limit, and it does not control requests per minute.

Each physical attempt holds a permit through response consumption and response
stream close, including errors and cancellation. One HTTP client is reused across
the logical crawl's retries; closing its idle connection pool happens after the
final attempt and does not hold an attempt permit. Enabled admission streams even
without a byte cap, preserving complete text and charset decoding. Response cleanup
drains before release, so cancellation or a retry deadline may take longer to return
if local close is slow; cancellation still wins if cleanup also fails. This cannot
stop work already running remotely. Readability extraction and retry backoff hold no
permit. Every retry joins admission again. Existing retry eligibility, Retry-After
floors and decoded response byte caps apply.

Waiting is bounded FIFO: full queues return terminal local
`Error: Local Jina request admission rejected: queue full` without HTTP dispatch.
Expired waits return `Error: Local Jina request admission rejected: wait expired`.
Neither is described as a provider/network failure, fabricates a provider 429, or
triggers a retry. Cancellation removes queued tickets. Waiting consumes the original
retry budget when retries are enabled; the earlier of that deadline and
`max_wait_seconds` applies and is checked again at dispatch. With retries disabled,
only queue wait is bounded by admission, and the existing HTTP timeout semantics
still apply.

#### Jina crawl diagnostics

Set `log_level: debug` in root `config.yaml` and restart the Gateway to enable
`deerflow.community.jina_ai.jina_client` completion summaries. INFO emits no new
summary. Each logical crawl emits one `Jina crawl completed` message containing:

- `outcome`: `success`, `error`, or `cancelled`.
- `reason`: `success`, `empty_response`, `response_limit`, `invalid_configuration`,
  `nonretryable_http`, `attempt_exhaustion`, `retry_after_unfit`,
  `budget_exhaustion`, `request_failure`, or `cancellation`.
- `attempts`: calls started at HTTPX's POST/stream API, including failed connections;
  zero for rejected settings. This does not prove remote delivery.
- `elapsed_seconds`: monotonic duration through completion/cleanup.
- `backoff_seconds`: measured time awaiting retry sleep, including a partially
  cancelled wait, rather than the planned delay. Neither duration estimates
  provider latency or cost.

Fields remain in the message in plain and enhanced JSON logging. Existing
`logging.enhance` trace filtering supplies the inherited request trace ID when
enabled; no new ID is created. Concurrent crawls keep independent counters but
may share a request trace. Summaries contain no URL, credentials, response body,
headers, or exception text. Existing error logs and return values are unchanged.
Emission is best effort if a logging handler fails. These provider-local records
explain internal retry decisions; they do not replace tracing or tool results.

#### Jina response byte budget

On the same Jina `web_fetch` tool entry, optionally set `max_response_bytes: 1048576`
(for example, 1 MiB). This uses existing tool configuration extras; no model-facing
argument is added. Omitted or `null` preserves the buffered default unless request
admission is enabled. An enabled
value must be a positive integer; booleans, strings, fractions, zero and negative
values return `Error:` before HTTP client creation or network activity.

Enabled fetches stream and count actual content-decoded bytes (after decompression,
before text decoding), ignoring `Content-Length`. Exactly the limit is accepted.
The first chunk exceeding it stops consumption and closes the response, returning
an explicit size `Error:` without body content, partial success or readability
extraction. The tool result retains the received HTTP status. Oversize responses
are terminal for all statuses, including 502/503/504. Each retry response has its
own counter within the existing shared time budget. Streams close on success,
errors, cancellation and read failures. Responses within the limit retain charset
decoding and existing status/retry handling.

This limits response retention/consumption, not wire-byte bandwidth or allocations
inside HTTPX's decompressor; it is not a hard process-memory bound. The final
Markdown truncation at 4096 characters is unchanged and independent of this option.

Serper `web_search` also accepts the optional model argument
`time_range: "day" | "week" | "month" | "year"`. For example,
`{"query": "Python releases", "time_range": "week"}` sends `tbs: "qdr:w"`
to Serper. Omitting `time_range` or passing `null` omits the recency constraint from the
search request. This option does not change Serper `image_search`.

#### Serper retries

Both Serper `web_search` and `image_search` accept these operator-only settings
in their respective `tools` entries (the model-facing arguments are unchanged):

```yaml
max_retries: 0             # Default off; integer 0–3 extra requests
retry_budget_seconds: 30   # Default 30; finite number >0 and <=300
```

Set `max_retries: 1` to enable recovery. Booleans, strings, nulls, out-of-range
values, and non-finite budgets return a structured configuration error before
HTTP. The three-retry cap limits additional quota/cost; the 300-second budget
cap limits scheduling waits. No billing or idempotency guarantee is claimed.

Only connection establishment failures (`ConnectError`/`ConnectTimeout`) and
HTTP 502/503/504 are retried. HTTP 429 requires a valid `Retry-After` hint.
Authentication errors, other statuses, read/write timeouts, malformed successful
JSON and tool/result-processing failures are never retried.

Backoff uses equal jitter: 0.25–0.5, 0.5–1, then 1–2 seconds. Valid nonnegative
integer seconds or HTTP-date `Retry-After` hints on 429/503 set a minimum wait
(past dates mean zero). HTTP dates include asctime and RFC 850 forms; RFC 850
two-digit years resolve to the most recent matching year no more than 50 years
in the future. Invalid hints leave 503 on local backoff;
429 stays terminal. A hint or backoff that reaches/exceeds the remaining budget
returns the last error without another request or a shortened wait.
Both budget checks log `Serper retry time budget exhausted` at warning level,
distinguishing budget stops from exhausting all configured attempts without
changing the returned error.

One monotonic scheduling deadline starts before client creation, counting elapsed
requests and waits; it is checked before waiting and again before a retry.
It does **not** interrupt active synchronous HTTP requests, response streaming,
or worker threads. HTTPX's unchanged 30-second timeout applies per network phase,
so this is **not** a hard end-to-end wall-clock deadline. The initial request is
always allowed. Payload, API key, domain restrictions and time range stay identical
across attempts; errors still report the cleaned original query. No refill,
cache, global limiter or model-level retry is added.

#### Serper endpoints

To use a Serper-compatible provider for web and image search, set
`SERPER_BASE_URL` to its base URL without `/search` or `/images`, and set
`SERPER_API_KEY` to that provider's key. The default base URL is
`https://google.serper.dev`.

Each Serper tool can override the environment independently in `config.yaml`:

```yaml
tools:
  - name: web_search
    group: web
    use: deerflow.community.serper.tools:web_search_tool
    base_url: https://proxy.example/api
    api_key: $SEARCH_PROVIDER_API_KEY
  - name: image_search
    group: web
    use: deerflow.community.serper.tools:image_search_tool
    base_url: https://images.example/api
    api_key: $IMAGE_PROVIDER_API_KEY
```

A non-empty string `base_url` in the requested tool's entry takes precedence
over `SERPER_BASE_URL`. Missing, non-string or whitespace-only tool values fall
back to the environment. An unset, empty or whitespace-only environment value
keeps the default endpoint. Leading/trailing whitespace and trailing slashes
are removed before appending `/search` or `/images`. A tool's `api_key` similarly
overrides `SERPER_API_KEY`; neither tool inherits the other's endpoint or key.
Both settings are read from the same captured tool configuration, so a hot
reload cannot pair the old provider's endpoint with the new provider's key.

Overrides must be absolute `http://` or `https://` URLs with a host and valid
port. Query strings and fragments (including empty `?`/`#` markers) are rejected
before HTTP. Invalid overrides return a configuration error naming
`base_url`/`SERPER_BASE_URL` without exposing the configured value; they do not
fall back to another host.

These are operator-controlled settings, not model-supplied arguments. Choose a
trusted provider: the key is sent to the configured host in the `X-API-KEY`
header, never in a query parameter. Endpoint configuration does not change the
existing validation of returned image URLs or web source filters. The endpoint
is resolved once before transport so it can remain constant across retry attempts.
Override debug diagnostics show the effective endpoint without URL credentials,
query or fragment; result-URL guards do not restrict the operator's API host.

#### Exa endpoints

To use an Exa-compatible provider for the Exa `web_search` and `web_fetch`
tools, set `EXA_BASE_URL` to its base URL (without `/search` or `/contents`)
and `EXA_API_KEY` to that provider's key. Each tool entry can instead set its
own `base_url`; a non-blank string there takes precedence over `EXA_BASE_URL`.
When neither is set, the SDK default `https://api.exa.ai` is used.

```yaml
tools:
  - name: web_search
    group: web
    use: deerflow.community.exa.tools:web_search_tool
    base_url: https://exa-compatible.example
    api_key: $EXA_COMPATIBLE_API_KEY
```

Overrides must be absolute `http://` or `https://` URLs with a host and valid
port, without a query string or fragment. Surrounding whitespace and trailing
slashes are removed. An invalid override returns a configuration error that
does not echo the configured value and does not fall back to another host. The
key is sent to the configured host in the `x-api-key` header.

The endpoint fetches pages for `web_fetch` in its own network, so `web_fetch`
screens a configured base URL like the other delegated fetch backends: a host
that resolves to a loopback, private or unverifiable address is refused unless
the tool entry sets `network_isolation_confirmed: true`.

#### DuckDuckGo source filters

```yaml
tools:
  - name: web_search
    group: web
    use: deerflow.community.ddg_search.tools:web_search_tool
    max_results: 5
    include_domains: [docs.python.org, developer.mozilla.org]
    exclude_domains: [ads.example.com]
```

The DDG `web_search` entry accepts optional deployment-level `include_domains`
and `exclude_domains`. Each list accepts at most 10 entries before
deduplication. Omitted or empty lists impose no restriction; any non-list value,
including explicit `null`, or an invalid entry returns a configuration error
before constructing the DDGS client. Validation logs and the `error` value name
the field and generic reason without echoing the query or configured domain
values; the top-level `query` field remains present.

Entries use the same DNS/IDNA normalization as Serper: lowercase names, one
optional trailing dot, 1–63 character labels, at least two labels, and at most
253 characters after normalization. Scheme, path, port, wildcard, userinfo,
query operators, IP literals and single-label hosts are rejected. Matching
accepts the exact host or a dot-delimited subdomain, and exclusion wins over
inclusion. Duplicates are removed after normalization.

DDG applies these lists only as a stable post-filter over the current upstream
result set. It does not add `site:` operators, refill results, or issue a second
request. `max_results` remains the upstream request count; no additional local
`[:max_results]` slice is applied. Returned rows can therefore be fewer than
`max_results`, including zero, while an upstream that returns more matching rows
than requested keeps all of them. `total_results` is the actual filtered count.

With either filter enabled, an empty upstream result or a fully filtered result
set returns a successful empty envelope. Without filters, an empty upstream
result keeps the existing `No results found` error. Search failures always stay
structured errors. Malformed/non-HTTP(S) URLs, userinfo, invalid hosts, and ports
that cannot be parsed or exceed 0–65535 are removed only when filtering is
enabled; omitted/empty-filter request and output behavior remains unchanged.
These settings do not affect `image_search` or the model-facing tool schema.
Source selection is not a factuality guarantee or a fetch allowlist.

#### You.com source filters

Replace the existing `web_search` entry in `config.yaml` with this one.

```yaml
tools:
  - name: web_search
    group: web
    use: deerflow.community.youcom.tools:web_search_tool
    max_results: 5
    include_domains: [example.com]
    exclude_domains: [ads.example.com]
```

Only operators can set these lists. Each accepts up to 10 domains before
deduplication and follows the [DuckDuckGo domain rules](#duckduckgo-source-filters).
Entries match the exact host and its subdomains. Exclusion takes precedence.
Omitting both lists or leaving them empty (`[]`) preserves existing behavior.
Invalid settings fail before any request. The validation log and `error` field
contain only the field name and reason.

With or without an API key, DeerFlow filters the original URLs locally,
preserving the order within each section (web first, then news). It applies
`max_results` to the remaining rows before the usual URL safety checks.
The request stays unchanged and DeerFlow makes no extra requests to replace
discarded results. With either filter enabled, the tool returns `[]` when
You.com finds no results or filtering removes every result. Without filters,
an empty response keeps the existing `No results found` error.

#### Serply source filters

Set `SERPLY_API_KEY` and configure the `web_search` entry in `config.yaml`.
The same filters apply to the `search`, `news` and `scholar` verticals.

```yaml
tools:
  - name: web_search
    group: web
    use: deerflow.community.serply.tools:web_search_tool
    vertical: news
    max_results: 2
    include_domains: [example.com]
    exclude_domains: [ads.example.com]
```

Each optional list accepts up to 10 domains before deduplication and follows
the [DuckDuckGo domain rules](#duckduckgo-source-filters). Omit a list or use
`[]` to leave it unrestricted. Explicit `null`, other non-list values and
invalid domains cause a configuration error before any request.

DeerFlow checks the original result URLs locally. Each domain matches the
exact host and its subdomains, and exclusion takes precedence. DeerFlow keeps
the original order and applies `max_results` after filtering. The query and
requested count stay unchanged. Filtering can leave fewer matches than
requested because DeerFlow makes no extra requests.

For Scholar, the article link determines whether to keep the row. DeerFlow
checks the PDF link separately and sets `pdf_url` to `""` if the link falls
outside the filters or fails the usual URL safety checks.

With either list active, the tool returns `results: []` and `total_results: 0`
if Serply finds no results or every row is filtered out. With both filters
disabled, an empty search still returns `No results found`. HTTP and response
format errors remain errors.

#### Serper source filters

```yaml
tools:
  - name: web_search
    group: web
    use: deerflow.community.serper.tools:web_search_tool
    max_results: 5
    include_domains: [example.com, bücher.de]
    exclude_domains: [ads.example.com]
```

Each optional list accepts at most 10 entries (before deduplication). Omitted or
empty lists impose no restriction; explicit `null`, non-lists, or any invalid
entry return a configuration error before HTTP. Validation failures are also
logged without query or configured domain values. Entries must be domain names:
no surrounding whitespace, scheme, path, port, wildcard, IP literal or query
operator. Names are lowercased, one trailing dot is removed, and Python's IDNA
codec converts Unicode names to ASCII. DNS labels must be 1–63 characters and
the normalized domain at most 253 characters, with at least two labels.
Duplicates are removed after normalization.

Matching uses the exact hostname or a dot-delimited subdomain; `example.com`
does not match `notexample.com` or `example.com.evil.com`. Exclusion wins over
inclusion. With either list non-empty, malformed/non-HTTP(S) result URLs,
credentials in URLs, and invalid hosts or ports are discarded. No DNS lookup
or redirect resolution is performed. Unconfigured/empty-filter behavior stays
unchanged, including the legacy query trimming and 500-character truncation.

The adapter appends Google query operators, for example
`(news) (site:example.com OR site:example.org) -site:ads.example.com`, in the
existing Serper `q` field; it sends no provider-specific domain JSON fields.
After the existing query cleanup, the complete filtered query must fit 500
characters or the tool returns an error before HTTP. Operators are never
truncated or dropped. Model-supplied operators can affect upstream retrieval,
so the local hostname check always enforces the configured scope. The returned
`query` remains the cleaned original query, without appended restrictions,
including on provider errors.

`time_range` still maps to `tbs`, and `max_results` caps the filtered results.
`total_results` reports the actual remaining count (zero with `results: []`
when none survive). No refill or relaxed-filter requests are made.
These settings do not affect `image_search` or the model-facing tool schema.
Source selection is neither a factuality guarantee nor a global URL-access
policy for fetch tools, browsers, or redirects.

Provider validation: [Google documents `site:` and subdomain behavior](https://developers.google.com/search/docs/monitor-debug/search-operators/all-search-site)
and [search exclusion syntax](https://support.google.com/websearch/answer/2466433).
[Serper describes its Google Search API](https://serper.dev/), but live Serper
operator handling has not been verified here. Upstream operators are best-effort;
offline mocked tests verify request composition and local filtering, not provider
retrieval behavior. No paid API calls are needed for the regression suite.

#### DeepSeek Web Search

DeepSeek's `web_search` provider calls the official Chat Completions endpoint
with the server-side `deepseek_web_search` tool. Set `DEEPSEEK_API_KEY` in the
Gateway environment and replace the active search provider in `config.yaml`:

```yaml
tools:
  - name: web_search
    group: web
    use: deerflow.community.deepseek.tools:web_search_tool
    api_key: $DEEPSEEK_API_KEY
    model: deepseek-flash
    thinking: false
    max_results: 5
    timeout_seconds: 180
    max_tokens: 8192
```

Set `thinking: true` to enable DeepSeek's multi-step thinking search. This
controls the model inside the search tool independently of the main DeerFlow
model. Boolean strings such as `"false"` are accepted for environment-variable
configuration. The default model is `deepseek-flash`; use a model that supports
DeepSeek's server-side web tools. See the official
[web tools documentation](https://api-docs.deepseek.com/zh-cn/guides/web_tools/).

The tool accepts `query` and `max_results` and returns JSON with `query`,
`total_results`, `results` (`title`, `url`, `snippet`), `answer`, and `truncated`.
Source URLs use the shared public-URL policy and are deduplicated. Sources cited
by the generated answer take priority, with search snippets preserved when
available. When retained sources have valid citation ranges, each result also
has a response-local `source_id`, and a top-level `citations` list pairs each
`excerpt` with its supporting `source_ids`. Resolve those IDs to the returned
source titles and URLs when citing a claim. For example:

```json
{"excerpt": "A claim supported by two pages.", "source_ids": [1, 2]}
```

Each distinct original range is represented once, in answer order, even when
several sources cite it. Identical text at different ranges remains separate.
Excerpts stay paired with their sources through tool-result sanitization and
optional PII redaction. If either boundary falls inside a redacted value, the
excerpt includes the whole placeholder. Responses without valid retained ranges
omit `citations` and `source_id`, keeping their usual fields. Long answers or
distinct long overlapping excerpts still use the normal tool-output budget and
externalization policy. `max_results` defaults to 5 and is capped at 50.
A configured value takes precedence over the tool argument. It limits returned
source links, while DeepSeek controls how many searches it executes and what
answer it generates.

`timeout_seconds` bounds the request, including server-side search and reasoning.
`max_tokens` bounds generated output, including thinking. Both accept positive
numeric values or environment-variable strings. Boolean limits are rejected.
The API key can also be set directly through the tool's `api_key` field.
Configured keys take precedence over `DEEPSEEK_API_KEY`.

DeepSeek decides whether to search. A completed response with no usable public
sources returns `No results found`. Provider failures, malformed payloads,
timeouts and output-budget exhaustion return structured errors. A partial
response with usable sources sets `truncated: true` when it reaches its output
limit. Cancellation waits for HTTP transport cleanup to complete, including when
the caller is cancelled repeatedly during client teardown. Requests have no
automatic retries. DeepSeek bills model inference and server-side search/fetch
calls.

Offline regression tests use HTTPX mock transports. To explicitly run the paid
API checks for both thinking modes, export `DEEPSEEK_API_KEY` and run from
`backend/`:

```bash
DEER_FLOW_RUN_LIVE_TESTS=1 uv run pytest tests/test_deepseek_search_live.py -q
```

**Built-in Tools**:
- `web_search` - Search the web (DuckDuckGo, Tavily, Brave, Serper, Serply, Exa, InfoQuest, Tencent Cloud WSA, DeepSeek, Firecrawl, fastCRW, GroundRoute, Sofya, SpecStream, You.com)
- `web_fetch` - Fetch web pages (Jina AI, Crawl4AI, Exa, InfoQuest, Firecrawl, fastCRW, GroundRoute, Browserless, Sofya, SpecStream, Tavily, Unbrowse)
- `web_capture` - Capture rendered webpage screenshots as artifacts (Browserless)
- `image_search` - Search for reference images (DuckDuckGo, InfoQuest, Serper, Brave)
- `ls` - List directory contents
- `read_file` - Read file contents
- `write_file` - Write file contents
- `str_replace` - String replacement in files
- `bash` - Execute bash commands

In the local sandbox, a UTF-8 encoding error during `str_replace` or a
`write_file` overwrite leaves the original file intact. Windows writes in
place, so a disk failure during the write can still leave a partial file.

#### Delegated Fetch Backend Isolation

Browserless, Crawl4AI, Firecrawl, and fastCRW perform navigation, redirects,
DNS resolution, and subresource loading in the backend's own network namespace.
Checking the submitted URL in the Gateway cannot constrain these later requests.
For `web_fetch`, and Browserless `web_capture`, DeerFlow therefore refuses to
delegate to a private, loopback, or otherwise unverifiable backend by default.
HTTP(S) backend endpoints resolving only to public addresses do not require an
isolation acknowledgement.

The backend endpoint is the tool's `base_url`. Browserless defaults to
`http://localhost:3032`, Crawl4AI to `http://localhost:11235`, and Firecrawl to
its SDK's public cloud endpoint when `base_url` is unset. fastCRW uses
`base_url`, then `CRW_API_URL`, then `https://fastcrw.com/api`. The guard checks
the effective endpoint, including environment references in the config.

Before enabling a self-hosted backend, enforce an outbound policy on that
service that blocks private, loopback, link-local, shared (`100.64.0.0/10`),
other non-global, and cloud-metadata destinations, including redirects and
subresources. Then set `network_isolation_confirmed: true` on each tool using
that backend. Browserless fetch and capture are separate tool entries and each
needs the setting. Run `make doctor` to check for configurations that would be
refused. Existing localhost deployments need this migration before fetching or
capturing pages after an upgrade.

`network_isolation_confirmed` is an operator acknowledgement; it does not
install or verify an egress policy. `allow_private_addresses: true` controls
the submitted target URL only and never bypasses backend screening. Reserve it
for intentional internal targets and explicitly account for those destinations
in the backend's outbound policy. Neither setting relaxes the HTTP(S) requirement.
Backend DNS screening happens at validation time and does not pin the subsequent
client connection, so it cannot by itself close a DNS-rebinding window.

Browserless can be configured as an opt-in visual capture tool after its egress
policy is in place:

```yaml
tools:
  - name: web_capture
    group: web
    use: deerflow.community.browserless.tools:web_capture_tool
    base_url: http://localhost:3032
    # token: $BROWSERLESS_TOKEN
    network_isolation_confirmed: true  # Only after isolating Browserless egress
    output_format: png
    full_page: true
    viewport_width: 1280
    viewport_height: 720
    # allow_private_addresses: false  # SSRF guard; keep false in production
```

`web_capture` writes screenshots to the current thread's `/mnt/user-data/outputs`
directory and presents the image path through the standard artifact mechanism. By
default it refuses URLs that resolve to private, loopback, link-local,
shared (`100.64.0.0/10`, used by CGNAT and Tailscale), other non-global, or
cloud-metadata addresses; set `allow_private_addresses: true` only when you
intentionally point the tool at an internal target.

Each Browserless tool entry reads its request timeout from `timeout_s`, with
`timeout` as an alias when `timeout_s` is absent. The default is 30 seconds.
Zero, negative, and non-finite values fall back to the default with a warning.
Strings that cannot be parsed as numbers also trigger this fallback. HTTPX can
time out immediately for non-positive values. It raises an error for NaN and
applies no deadline for positive infinity. Browserless preserves positive finite
values in seconds, including very large values.

Both `web_fetch` (Browserless provider) and `web_capture` need a running
Browserless instance. You can point `base_url` at [Browserless Cloud](https://www.browserless.io/)
(set `BROWSERLESS_TOKEN`) or run one locally with Docker:

```bash
# Browserless listens on port 3000 inside the container; map it to 3032 to
# match the default base_url (http://localhost:3032). Recent Browserless
# images always require a token — if you don't pass one, a random token is
# generated and requests without it are rejected — so set it explicitly.
docker run -d --name browserless -p 127.0.0.1:3032:3000 -e "TOKEN=local-dev-token" ghcr.io/browserless/chromium
```

Publishing a port does not isolate outbound traffic. Apply the egress policy
appropriate to your container platform before setting
`network_isolation_confirmed: true`; the command above only starts the service.

Then set the same token so the tool sends it (uncomment `token: $BROWSERLESS_TOKEN`
in the config above):

```bash
export BROWSERLESS_TOKEN=local-dev-token
```

Verify the instance is reachable before enabling the tool:

```bash
curl -sS "http://localhost:3032/screenshot?token=local-dev-token" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com", "options": {"type": "png"}}' \
  -o /tmp/browserless-check.png  # writes a PNG on success
```

For Docker Compose deployments, run Browserless as a service and point `base_url`
at the service name (e.g. `http://browserless:3000`) instead of `localhost`. See
the [Browserless project](https://github.com/browserless/browserless) for full
deployment and configuration options.

### Reading Referenced Conversations

Enable the read-only Gateway tool through the existing tools list:

```yaml
tools:
  - name: read_conversation
    group: conversation
    use: deerflow.tools.conversation:read_conversation
```

It is off by default. A run must explicitly submit `conversation_references`
and have `runs:read` permission before the lead agent receives this tool.
Custom agents must also permit the `conversation` tool group where they restrict
groups. References are limited to owned threads and the current run; they do not
enable history discovery, memory extraction or cross-user access. See the
[request contract and limits](API.md#referencing-a-previous-conversation).
Once the tool is listed, `GET /api/features` reports
`conversation_references.enabled: true` and the per-run cap, so a client can
show an entry point only where the tool exists; SDK clients that cannot add
top-level request fields pass the list as `context.conversation_references`.

Reader pages are sized to stay within the `tool_output` budget for
`read_conversation` (12,000 serialized characters by default), so they are not
externalized to `.tool-results`. To allow larger pages, raise
`tool_output.tool_overrides.read_conversation`; a page still holds at most
20,000 text characters.

### Sandbox

DeerFlow supports multiple sandbox execution modes. Configure your preferred mode in `config.yaml`:

> **Startup sandbox binding & `sandbox.options`**: DeerFlow validates and binds one active sandbox configuration per process (`EffectiveSandboxBindingSpec`, inspectable via `get_active_sandbox_binding()`) at Gateway startup, `DeerFlowClient` initialization, and unbound cold `get_sandbox_provider()` while keeping provider construction lazy. Initializing a second host or client with an incompatible sandbox configuration fails fast with `SandboxConfigBindingError` (or `SystemExit` at Gateway startup), while equivalent normalized configurations reuse the active binding; bare `AppConfig.from_file()` does not invoke the validator automatically. After hot-reloading `config.yaml`, `get_app_config().sandbox` reflects disk state while the active startup binding, lazy provider construction snapshot (used when the provider singleton is constructed), and provider singleton remain pinned until process restart. `sandbox.options` is an optional **startup-only** mapping (default `{}`) for new, external, and migrated sandbox providers; built-in providers keep their existing top-level `sandbox.*` fields, and changing `sandbox` or `sandbox.options` requires restarting the process.

**Local Workspace** (provides workspace file tools):
```yaml
sandbox:
   use: deerflow.sandbox.local:LocalSandboxProvider # Local execution
```

**Docker Execution** (runs sandbox code in isolated Docker containers):
```yaml
sandbox:
   use: deerflow.community.aio_sandbox:AioSandboxProvider # Docker-based sandbox
   prewarm: true # optional: overlap likely sandbox work with the first model call
   prewarm_max_concurrent: 1 # pending or ready-but-unused prewarms per process/provider
```

For AIO images on the supported semver line (`1.9.3` through the recommended
`1.11.0` image), `sandbox.bash_command_timeout` is enforced server-side through
the `hard_timeout` API when the image exposes it. DeerFlow's legacy frozen
`all-in-one-sandbox:latest` image predates that API, so only the host-side
request is bounded there. On supported semver AIO images, `list_dir` uses a 60
second server-side hard timeout with a 65 second no-retry host envelope; the
frozen legacy image only gets the bounded host wait. Timed-out or otherwise
ambiguous commands are never replayed, and a partial `list_dir` result is never
returned as a complete listing.

Explicit AIO shell/bash session creation is a separate control-plane
operation. DeerFlow bounds those create requests to 5 seconds with SDK
retries disabled. If a response cannot prove whether creation committed,
DeerFlow does not replay the create or execute on that session id. The
affected creation plane is quarantined, bounded best-effort session cleanup
is attempted, and the container is recycled instead of being returned to the
warm pool. Session-level cleanup does not clear that quarantine because a
timed-out create may commit after cleanup has already returned.

`prewarm` is disabled by default and applies only to providers whose sandbox
catalog capability declares `supports_prewarm` (currently the built-in `aio` and
`vefaas` providers), with an unconditional outer execution-lease cleanup: the
Gateway/embedded run worker and native subagent executor. Direct
`create_deerflow_agent(...).ainvoke()` and `.astream()` calls retain ordinary
lazy acquisition even when this setting is on.
For likely sandbox turns (for example, code fences or explicit shell commands),
startup can overlap the first model call. Authorization is checked before
speculation and checked again when a tool uses the sandbox. The acquisition
belongs to the run's execution lease; cancellation, model failure, and turns
without a sandbox tool drain startup and release that owner. Unused sandboxes
follow the provider's normal warm-pool/idle cleanup policy, so false positives
can still consume resources until eviction.

Internal prewarm handles and the non-serializable cleanup marker belong only in
server-owned runtime context, never checkpoint state. Register the marker only
inside an unconditional async execution-lease cleanup; revoke it during cleanup,
which must drain startup and release the owner even if no sandbox ID was published.

`prewarm_max_concurrent` is a positive integer, default `1`. It bounds pending
and ready-but-unused prewarms for each provider instance in a process. When
full, DeerFlow skips speculation without queuing or delaying foreground tools.
The limit is not a total-container cap or a deployment-wide quota; multiple
Gateway processes have separate budgets. Other providers and synchronous
embedded calls keep their existing acquisition behavior. Restart after changing
these settings. Use the [sandbox benchmarks](../scripts/benchmark/sandbox/README.md)
to measure first-tool wait, unused speculation, and resource pressure on your host.

For AIO sandboxes, `sandbox.auto_restart` defaults to `true`. DeerFlow checks
cached containers before reuse on acquire or the next tool call, including
tools with isolated skill views. Checks for the same sandbox run one at a
time, so parallel tool calls can wait for a slow runtime health check.
Recovery verifies the runtime's identity and retires a confirmed failure under
the ownership lease before acquiring a replacement.

For remote AIO, a cold acquire that misses the active and warm pools verifies
an existing Pod before the first tool call. It checks the Pod UID, Service
binding and readiness, probes `GET /v1/sandbox`, then takes the ownership lease
before rechecking that the same ready Pod still serves that URL. This blocks
the previous Gateway's idle reaper during the final check. If verification
fails or the lease lapses or changes hands, the Gateway discards the client
and defers acquisition. A missing Service permits creation only after the provisioner
confirms the Pod is absent. This cold-admission gate does not extend to warm-pool
reclaim or startup orphan adoption, which retain their existing liveness policy.

During a handoff, the previous Gateway keeps the remote connection open for
existing executions and SDK operations. Once it observes ownership loss, it
stops lending that client to new callers. Acquisitions defer until existing
work drains, then verify the Pod and endpoint through cold discovery. This
also applies if the previous Gateway reclaims a lapsed lease after a failed
handoff.

Cold replacement rechecks the Pod's failure or policy mismatch under the
teardown lease. The Gateway checks ownership immediately before recording
the Pod UID in shared quarantine and again before sending DELETE.
Enabled shell and Bash capacity checks require positive
integer limits. Missing or invalid limits defer acquisition. Resuming a
quarantined Pod deletion requires a record for its exact UID and follows
the same cross-Gateway recovery grace as a new replacement. If the Service
has already disappeared, periodic Service listings preserve that grace
while the UID remains quarantined and unowned. A record for an older UID
does not prevent adoption of a verified successor.

Upgrade the [provisioner](../../docker/provisioner/README.md) before the Gateway.
Single-sandbox status and list requests are read-only. Service binding proof
comes from the UID returned during Pod creation. Status reads and idempotent
creates preserve existing Service annotations. A missing or stale binding
requires operator-coordinated draining and replacement of the affected Pod and
Service, respecting active users and ownership leases. Repeated reads leave
that proof unchanged. Cold discovery requires no additional RBAC permissions.

Missing cold-adoption fields report the required provisioner-first upgrade;
an unverified binding identifies the missing creation proof and controlled replacement;
a false readiness value reports the Pod's readiness wait. Missing evidence
still defers cold adoption when automatic restart is disabled. Retrying never
turns an uncertain observation into permission to create or delete a Pod.

The schema check precedes phase-specific deferrals, so older provisioners also
report the upgrade hint for Pending or Terminating Pods. Debug logs for the
check after probing identify changes to presence, generation, URL, broker mode
or replacement state using field names only, with snapshot values omitted.

Set `sandbox.auto_restart` to `false` to skip proactive liveness checks on cached clients.
Docker network restrictions still apply, and failures reported by an existing
client still go through recovery. Restart the Gateway to apply this setting.
A command that was already submitted is never replayed automatically.

**BoxLite micro-VM Sandbox** (runs sandbox code in daemonless OCI micro-VMs):
```yaml
sandbox:
   use: deerflow.community.boxlite:BoxliteProvider
   image: python:3.12-slim
   memory_mib: 1024                 # optional per-box memory cap
   cpus: 2                          # optional per-box vCPUs
   replicas: 3                      # max active + warm VMs per gateway process
   idle_timeout: 600                # warm VM idle seconds before stop; 0 disables idle reaping
   environment:
      PYTHONUNBUFFERED: "1"
```

Install the optional runtime before selecting this provider:

```bash
pip install "deerflow-harness[boxlite]"
```

BoxLite boxes are named from the effective `(user_id, thread_id)` scope and are
released into an in-process warm pool after each turn. The same user/thread can
reclaim its warm VM on the next acquire; different threads cannot share a VM.
`replicas` caps active plus warm VMs. When the cap is reached only warm VMs are
evicted; active VMs continue and the provider may temporarily exceed the cap if
all boxes are active.

**Docker Execution with Kubernetes** (runs sandbox code in Kubernetes pods via provisioner service):

This mode runs each sandbox in an isolated Kubernetes Pod on your **host machine's cluster**. Requires Docker Desktop K8s, OrbStack, or similar local K8s setup.

Use the matching provisioner image for crash-loop detection and generation-fenced
recovery. An indeterminate health result alone permits cached reuse. A Pending
or Terminating Pod, or a Pod without a ready Service, defers reuse. Recovery
deletes the verified Pod UID and removes a Service only when it is bound to
that UID. Recovery preserves an unbound Service. Retaining missing or stale
creation proof can defer later cold adoption until operator-coordinated
replacement. If the Pod delete fails after Service removal, the next acquire
uses Pod presence to resume the recorded teardown.

```yaml
sandbox:
   use: deerflow.community.aio_sandbox:AioSandboxProvider
   provisioner_url: http://provisioner:8002
   provisioner_api_key: $PROVISIONER_API_KEY
```

When using Docker development (`make docker-start`), DeerFlow starts the `provisioner` service only if this provisioner mode is configured. In local or plain Docker sandbox modes, `provisioner` is skipped.

The provisioner answers `401` to every `/api/*` request without a matching
`X-API-Key`, and to every request while its `PROVISIONER_API_KEY` is empty. Set
`PROVISIONER_API_KEY` in the root `.env` (`openssl rand -hex 32`).
`make docker-start` passes it to the provisioner and the Gateway, and
`provisioner_api_key` sends it with every provisioner request.

Remote/provisioner backends default to explicit file synchronization because
DeerFlow cannot infer whether their `/mnt/user-data` mount points reference the
same storage as the Gateway. When the deployment guarantees that both sides use
the same thread user-data directories, opt out of that extra transfer:

```yaml
sandbox:
  use: deerflow.community.aio_sandbox:AioSandboxProvider
  provisioner_url: http://provisioner:8002
  provisioner_api_key: $PROVISIONER_API_KEY
  thread_data_mounts: true
```

Leave `thread_data_mounts` unset to retain backend auto-detection. Set it to
`false` to force explicit synchronization even for a local container backend.
Only set it to `true` after verifying the Gateway's
`users/{user_id}/threads/{thread_id}/user-data` directory and the sandbox's
`/mnt/user-data` are the same storage; a false positive skips synchronization
and makes newly uploaded files unavailable inside the sandbox.

See [Provisioner Setup Guide](../../docker/provisioner/README.md) for detailed configuration, prerequisites, and troubleshooting.

**E2B Cloud Sandbox** (runs sandbox code in [E2B](https://e2b.dev) cloud micro-VMs):

```yaml
sandbox:
   use: deerflow.community.e2b_sandbox:E2BSandboxProvider
   api_key: $E2B_API_KEY            # required; or set the E2B_API_KEY env var
   template: code-interpreter-v1     # e2b sandbox template id
   # domain: e2b.dev                # optional; for self-hosted e2b deployments
   home_dir: /home/user             # /mnt/user-data is remapped under this directory
   idle_timeout: 600                # forwarded to e2b's server-side set_timeout()
   replicas: 3                      # max concurrent sandboxes per gateway process
   mount_upload_deadline_seconds: 120  # per-sandbox time budget for mount uploads (seconds)
   ownership:                       # use Redis when more than one gateway shares E2B
     type: redis
     redis_url: $REDIS_URL
   reconciliation_interval_seconds: 60
   reconciliation_grace_seconds: 120
   reconciliation_orphan_ttl_seconds: 3600
   reconciliation_max_pages: 10
   reconciliation_max_items: 200
   reconciliation_max_seconds: 15
   mounts:                          # one-shot upload of host files at sandbox start
     - host_path: /path/on/host
       container_path: /home/user/shared
       read_only: false
   environment:                     # forwarded to the sandbox at create time
     OPENAI_API_KEY: $OPENAI_API_KEY
```

`e2b-code-interpreter` is bundled as a core dependency of `deerflow-harness`,
so no extra install step is needed; just supply your API key and switch the
provider in `config.yaml`.

Notes specific to `E2BSandboxProvider`:

- Each DeerFlow thread is bound to its E2B sandbox via metadata
  (`deer_flow_user`, `deer_flow_thread`, `deer_flow_skills_root`). Startup and
  periodic reconciliation probe every bounded candidate, adopt one healthy
  canonical sandbox, and reap duplicates after a grace period. A sandbox whose
  skills root differs from the provider's startup snapshot is never adopted and
  is reaped after the same grace period once no live peer owns it.
  Provider-tagged entries without a complete user/thread identity are reaped
  only after the orphan TTL.
- Ownership leases prevent one gateway from adopting or destroying a sandbox
  another live gateway is responsible for. The default in-memory store is safe
  only for one gateway process. Multi-worker/load-balanced deployments must use
  `sandbox.ownership.type: redis`; an existing Redis stream bridge configuration
  is inferred automatically.
- Reconciliation is bounded by page, item, and wall-clock limits. Its summary log
  exposes discovered, adopted, duplicate, deferred, killed, dead, and budget-exhausted
  counts for operational monitoring.
- Idle expiry is enforced server-side by e2b's `set_timeout()`. The provider
  refreshes the timeout on every release so warm sandboxes stay alive long
  enough for the next acquire.
- `mounts` are uploaded once when the sandbox starts; e2b cannot host bind-mount
  the gateway filesystem, so changes inside the sandbox are not reflected back
  on disk automatically. Use the `download_file` tool or write outputs under
  `/mnt/user-data/outputs/` (which is mapped to `home_dir/outputs/` inside the
  sandbox and surfaced through the standard artifact pipeline) to ship files
  back to the gateway.
- `mount_upload_deadline_seconds` sets the per-sandbox time budget for mount
  uploads. The provider checks it before each mount, during directory preflight,
  and before each SDK write. The deadline does not interrupt active filesystem or
  E2B SDK calls. Omitting the key preserves the 120-second default. Values below
  1 are clamped to 1; non-numeric or null values fall back to the default.

**OpenSandbox Remote Sandbox** (runs code through an OpenSandbox deployment):

```yaml
sandbox:
   use: deerflow.community.opensandbox:OpenSandboxProvider
   image: python:3.11
   api_key: $OPEN_SANDBOX_API_KEY     # optional when the SDK env var is set
   domain: localhost:8080             # OPEN_SANDBOX_DOMAIN fallback
   protocol: http
   request_timeout: 30                # management request timeout seconds
   ready_timeout: 30                  # create/readiness timeout seconds
   use_server_proxy: false            # proxy execd/file traffic through server
   secure_access: false               # per-sandbox endpoint token; Kubernetes + gateway mode only
   resource: {cpu: "2", memory: 4Gi}  # sandbox limits; omitted = SDK default 1 CPU / 2Gi
   resource_requests: {cpu: "1", memory: 2Gi}  # sandbox requests; omitted = server default
   thread_workspace: {size: 2Gi}      # optional: /mnt/user-data on a per-thread PVC (Kubernetes)
   sandbox_timeout: 14400             # remote lifetime; 0 = explicit cleanup
   bash_command_timeout: 600          # default remote command timeout seconds
   replicas: 3                        # active + warm cap per gateway process
   overflow_policy: wait              # optional: reject adds a process-local hard cap
   idle_timeout: 600                  # warm seconds before destroy; 0 disables
   environment:
      PYTHONUNBUFFERED: "1"
```

`use_server_proxy` and `secure_access` accept YAML booleans. Omitted or `null`
values default to `false`. Quoted values such as `"false"` cause a provider
startup error.

`resource` and `resource_requests` map resource names to Kubernetes quantities
(`cpu`, `memory`, or any name the OpenSandbox runtime accepts). They become the
sandbox's limits and requests. Without `resource`, the SDK asks for 1 CPU and
2Gi; without `resource_requests`, the server decides the requests.

Only Kubernetes runtimes apply `resource_requests`; the Docker runtime ignores
them. On Kubernetes, a request you omit defaults to its limit, and every request
must fit within its limit. That includes the SDK default limits: setting only
`resource_requests: {cpu: "2", memory: 4Gi}` sends limits of 1 CPU and 2Gi, and
the sandbox creation fails. Set `resource` whenever requests exceed those
defaults. Blank names or quantities and zero, negative or non-finite numbers
cause a provider startup error.

`thread_workspace` keeps a thread's `/mnt/user-data` (workspace, uploads,
outputs) on a PersistentVolumeClaim instead of inside the sandbox pod, so the
files survive a pod replacement (node drain, eviction) and a Gateway restart.
It is off when unset. With `size` set, every sandbox that belongs to a thread
mounts the claim `<claim_prefix><sandbox id>` (default prefix `deerflow-ws-`;
the sandbox id is the 16-hex token of the user and thread), so the next sandbox
of the same user and thread finds the files again and no other user shares
them. OpenSandbox creates the claim when it is missing (`ReadWriteOnce`,
`storage_class` or the cluster default).

- **One holder per claim.** Before it creates a sandbox, the provider
  terminates any earlier sandbox that still mounts the claim (left by a Gateway
  restart) and waits up to `ready_timeout` until it is gone. Like the warm pool,
  this assumes one Gateway process serves a thread at a time.
- **Deletion.** Deleting an upload removes the live sandbox's copy at once; a
  later sandbox drops uploads the Gateway no longer has when it starts.
  A replacement that reuses the filename is synced after remote cleanup runs.
  Deleting a thread empties its claim first, in the live sandbox or in a
  short-lived one (which deletes a claim it had to create), and fails (the
  thread stays) when that is not possible.
- **Retention.** OpenSandbox never deletes the claims, not even emptied ones:
  plan a job that removes claims no pod has mounted for a while.
- **Direct sandboxes only.** The claim is a per-sandbox volume. OpenSandbox
  rejects per-sandbox volumes for Pool-backed creates (`extensions.poolRef`),
  and pre-warmed Pool pods keep the storage they were created with. Use a
  non-pooled Kubernetes sandbox; a `BatchSandbox` template volume named
  `user-data` is replaced by the claim. Kubernetes runtimes only.

Install the optional SDK before selecting this provider:

```bash
pip install "deerflow-harness[opensandbox]"
```

The published backend images include the OpenSandbox SDK; images of v2.2.0
and earlier do not. Instead of `pip install`, you can add `opensandbox` to
`UV_EXTRAS`, in `.env` for `make dev`, `make docker-start` and `make up` or as a
build arg for your own image; the next `uv sync` then keeps the SDK, at the
version in `backend/uv.lock`.
A non-empty `UV_EXTRAS` replaces the extras detected from `config.yaml`, so
list every extra you need, e.g. `UV_EXTRAS=postgres,opensandbox`. The published
images use exactly that.

The provider creates a sandbox per effective user/thread scope and parks it in
an in-process warm pool after each turn. The same scope can reclaim it after a
health check; another user or thread cannot. Create-time readiness and
`/mnt/user-data/{workspace,uploads,outputs}` bootstrap failures are cleaned up
before `acquire()` returns. Each remote owns an independent SDK transport.
Operations renew the configured server-side lifetime, and commands without an
explicit timeout use `bash_command_timeout`; a longer explicit timeout extends
the renewal horizon to cover the command. Operations on one remote are
serialized so a shorter renewal cannot overwrite an in-flight command's
horizon. File transfer uses OpenSandbox's native filesystem API; bounded
`find`/`grep` commands implement the directory and content-search surface.
Downloads are restricted to `/mnt/user-data` and all file paths reject
traversal. Multi-process discovery and ownership coordination are not yet
implemented, so `replicas` is a per-Gateway-process soft cap by default. With
`overflow_policy: reject`, it becomes a process-local hard cap that also counts
in-flight creates. If all slots are occupied and no warm sandbox can be evicted,
acquisition raises `SandboxCapacityExceededError` before calling the SDK. This
can protect a namespace ResourceQuota only when one Gateway process owns the
provider and `replicas` does not exceed the quota's pod capacity.

**boxd Machine Sandbox** (runs each sandbox as an isolated [boxd](https://boxd.sh?ref=deer-flow) machine):

```yaml
sandbox:
   use: deerflow.community.boxd_sandbox:BoxdSandboxProvider
   boxd_api_key: $BOXD_API_KEY        # falls back to the BOXD_API_KEY env var
   # org: my-org                      # optional; the key's own org when omitted
   # region: fra                      # optional; fra or nyc
   # vcpu: 2                          # optional; 1, 2, 4 or 8 (memory 4G, 8G, 16G or 32G follows)
   # from_snapshot: my-snapshot       # optional; start machines from a prepared snapshot
   # auto_suspend_timeout: 300        # optional; idle seconds before a machine goes to standby
   # ready_timeout: 120               # seconds to wait for a new machine to boot
   # name_prefix: deer-flow-          # machine names are <prefix><scope>-<random suffix>
   # labels:                          # extra labels on every machine
   #    team: research
   replicas: 3                        # active + warm cap per gateway process
   idle_timeout: 600                  # warm seconds before the machine is deleted; 0 disables
   environment:
      PYTHONUNBUFFERED: "1"
```

Install the optional SDK before selecting this provider:

```bash
pip install "deerflow-harness[boxd]"
```

Instead of `pip install`, you can add `boxd` to `UV_EXTRAS`, in `.env` for
`make dev`, `make docker-start` and `make up` or as a build arg for your own
image; the next `uv sync` then keeps the SDK, at the version in
`backend/uv.lock`.
A non-empty `UV_EXTRAS` replaces the extras detected from `config.yaml`, so
list every extra you need, e.g. `UV_EXTRAS=postgres,boxd`.

Each `(user_id, thread_id)` scope gets its own Ubuntu machine, created with
`isolated: true`, so it joins no private network and holds no boxd
credentials. The API key stays in the Gateway. Machines carry the labels
`deer-flow: sandbox` and `deer-flow-scope: <scope id>`, so you can find them in
the boxd console or with the CLI. The provider creates `/mnt/user-data` and the
skills root (`skills.container_path`) as real directories on the machine, so
shell commands and file tools use the same paths.

A new machine for a thread receives the thread's uploads, workspace and outputs
files and the skills projection before `acquire()` returns, each as one archive
of at most 5,000 files and 128 MiB; files past that limit are skipped with a
warning, and a failed transfer deletes the machine and raises. An Agent with a
skill policy gets its own skills projection, and the machine sees only what was
uploaded. Work outside `/mnt/user-data` is lost when the idle reaper deletes a
machine. At the end of a turn, release copies
`/mnt/user-data/outputs` back to the thread's output directory (bounded by file
count, bytes and one shared 120-second deadline), then parks the machine in an
in-process warm pool. A stopped machine's output copy is skipped until a normal
sandbox call restarts it. The same scope reclaims it after a health check;
the idle reaper deletes it after
`idle_timeout`. Shutdown deletes every machine the provider tracks and can be
retried when a delete fails.
Machines discovered after a failed create use the same tracked deletion retries.

Commands run through `bash -lc`. Per-call environment variables travel as exec
options, never inside the command string. The command deadline (the caller's
timeout, else `bash_command_timeout`) is enforced in the machine, so a command
that runs over it ends with `Exit Code: 124` and keeps its partial output. A
stopped machine is started on the next call; a command that hit the stopped
machine is not repeated and returns an error. Machines in standby or
hibernation wake on the call. Downloads are restricted to `/mnt/user-data` and
capped while streaming. Like the other remote providers, `replicas` is a
per-Gateway-process soft cap.

**BytePlus veFaaS Cloud Sandbox** (runs each thread sandbox in a serverless [BytePlus veFaaS](https://www.byteplus.com/en/product/vefaas?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow) AIO sandbox; see the [veFaaS documentation](https://docs.byteplus.com/en/docs/vefaas/what-is-vefaas?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)):

```yaml
sandbox:
  use: deerflow.community.vefaas_sandbox:VeFaaSSandboxProvider
  # prewarm: true                      # optional: overlap sandbox creation with the first model turn
  vefaas:
    region: ap-southeast-1
    endpoint: https://vefaas.ap-southeast-1.byteplusapi.com
    function_id: $BYTEPLUS_VEFAAS_SANDBOX_APP_ID
    sandbox_base_url: $BYTEPLUS_VEFAAS_SANDBOX_BASE_URL
    access_key_env: BYTEPLUS_ACCESS_KEY_ID
    secret_key_env: BYTEPLUS_SECRET_ACCESS_KEY
    cpu_milli: 1000
    memory_mb: 2048
    timeout_minutes: 60
    # pause_on_idle: true              # optional: pause idle sandboxes and auto-resume
    # snapshot_on_idle: true           # optional: thread-scoped snapshots with retention pruning
    # snapshot_retention_days: 7
    # max_snapshots_per_sandbox: 3
    # precache_images:
    #   - cr-ap-southeast-1.cr.bytepluses.com/namespace/all-in-one-sandbox:latest
    # precache_on_startup: true
    tos_mount:
      enabled: false
      bucket: $BYTEPLUS_TOS_BUCKET
      prefix: deerflow-user-data
  replicas: 3
  idle_timeout: 600
  # ownership:                         # required when more than one gateway shares a veFaaS app
  #   type: redis
```

No extra Python SDK is needed — `VeFaaSSandboxProvider` talks to the veFaaS
OpenAPI (`Version=2024-06-06`, SigV4) over `httpx` and reuses `agent-sandbox`
for the AIO data plane. See the
[veFaaS sandbox provider README](../packages/harness/deerflow/community/vefaas_sandbox/README.md)
for the complete option reference, snapshot retention guidance, and TOS mount details.

Choose between local execution or Docker-based isolation:

**Option 1: Local Sandbox** (default, simpler setup):
```yaml
sandbox:
  use: deerflow.sandbox.local:LocalSandboxProvider
```

The local provider serves workspace file operations. To run shell commands, set
`sandbox.use` to an isolated provider such as `AioSandboxProvider`. Existing
configurations can still contain the deprecated `allow_host_bash` setting. The
local provider ignores it and logs migration guidance when it is set to `true`.
The Python provider loader resolves both canonical `pkg.mod:Class` paths and the
8 built-in short IDs (`local`, `aio`, `vefaas`, `opensandbox`, `e2b`, `boxlite`,
`boxd`, `tenki`). The standard Docker Compose launcher (`make docker-start` /
`scripts/sandbox-mode.sh`) recognizes short ID `aio` and both the canonical and
legacy AIO class paths; `scripts/doctor.py` recognizes those AIO spellings and
the `local` short ID, and `scripts/dev_multi_instance.py` recognizes the same
AIO spellings, while the setup wizard writes canonical class paths and treats
`local` as local. Sandbox
prewarm and `lark-cli` runtime detection use the catalog descriptors for all
built-in identifiers. Blank, unknown, or malformed
`sandbox.use` values — and any class path inside the `deerflow.sandbox.local`
namespace — fail closed for Bash gating;
unregistered external `pkg.mod:Class` providers should set `supports_isolated_bash`
(`True` or `False`) on their `SandboxProvider` subclass (capability checks never
import modules on the event loop, so the declaration takes effect once the
module is loaded or the provider is initialized; before first load or when
undeclared, external providers log a transitional warning once per `sandbox.use`
value).

When `LocalSandboxProvider` runs under `make up`, it runs inside the `deer-flow-gateway` container. In that mode, `sandbox.mounts[].host_path` is resolved from the gateway container's filesystem, not from your Docker host. If you need a local-sandbox custom mount in production Docker, bind the host directory into the gateway service first, then use the in-container path in `config.yaml`:

```yaml
# docker/docker-compose.yaml or an override file
services:
  gateway:
    volumes:
      - ${DEER_FLOW_REPO_ROOT}/.deer-flow/knowledge:/app/.deer-flow/knowledge:ro
```

```yaml
sandbox:
  use: deerflow.sandbox.local:LocalSandboxProvider
  mounts:
    - host_path: /app/.deer-flow/knowledge
      container_path: /mnt/knowledge
      read_only: true
```

If the configured `host_path` is not visible to the gateway process, DeerFlow logs an error and ignores that mount.

**Option 2: Docker Sandbox** (isolated, more secure):
```yaml
sandbox:
  use: deerflow.community.aio_sandbox:AioSandboxProvider
  port: 8080
  container_prefix: deer-flow-sandbox

  # Optional: Additional mounts
  mounts:
    - host_path: /path/on/host
      container_path: /path/in/container
      read_only: false
```

When you configure `sandbox.mounts`, DeerFlow exposes those `container_path` values in the agent prompt so the agent can discover and operate on mounted directories directly instead of assuming everything must live under `/mnt/user-data`. See [Skills and sandbox paths](#skills-and-sandbox-paths) for Windows, WSL, and Docker path examples.

Trailing slashes in `container_path` values are normalized when the config is loaded (`/mnt/reports/` behaves like `/mnt/reports`) — this applies to both `sandbox.mounts[].container_path` and `skills.container_path` — and the container root `/` or an empty value is rejected; mount a specific directory instead.

#### Sandbox network policy

Local Docker AIO sandboxes can opt into an outbound policy:

```yaml
sandbox:
  use: deerflow.community.aio_sandbox:AioSandboxProvider
  network:
    mode: allowlist
    allow_domains:
      - pypi.org
      - files.pythonhosted.org
      - registry.npmjs.org
    approval: prompt
    temporary_grant_ttl: 300
```

`open` (the compatibility default) keeps normal Docker egress. `isolated`
places each sandbox on a per-sandbox internal bridge and denies all outbound
traffic. `allowlist` uses the same bridge and a trusted sidecar that supports
HTTP and HTTPS CONNECT only. Exact domains and leading wildcards such as
`*.pythonhosted.org` are accepted; URLs, ports, and a catch-all `*` are
rejected. Traffic that ignores proxy environment variables still has no route
out of the internal bridge. DeerFlow also sets the upstream AIO image's
`PROXY_SERVER`/`PROXY_EXCLUDE` variables so its Chromium service uses the same
policy sidecar; standard upper/lower-case HTTP, HTTPS, and ALL proxy variables
cover shell and package-manager clients.

The sidecar is dual-homed between the sandbox's internal bridge and a separate
per-sandbox egress bridge with inter-container communication disabled. It is
never attached to Docker's shared default `bridge`, so unrelated containers
cannot reach its container address directly. Its published sandbox-API relay
also requires a cryptographically random per-sandbox token, so containers on
other bridge networks cannot use Docker's host-port mapping to bypass that
separation. Only the sidecar is attached to the egress bridge; outbound traffic
still goes through Docker NAT.

Plain HTTP connections carry exactly one fully framed, policy-checked request;
the sidecar closes the upstream connection afterward so a pipelined request
cannot reuse the first request's decision. HTTP field names are parsed once,
must use the RFC token grammar with the colon immediately following the name,
and malformed or ambiguous fields are rejected before any policy lookup or
forwarding. HTTPS CONNECT validates both the
CONNECT authority and the TLS ClientHello SNI without intercepting TLS. Because
the encrypted HTTP `Host`/`:authority` remains invisible, a deliberately
malicious client may still reach another virtual host co-located on an allowed
endpoint if that server accepts a mismatched inner authority. Deployments that
require strict origin-level HTTPS isolation should use `isolated` mode or an
operator-managed TLS-inspecting egress gateway.

With `approval: prompt`, a denied public domain becomes a Human Input card with
**Deny**, **Allow temporarily**, and **Allow for this sandbox** choices. DeerFlow
does not replay the failed command after approval because it may already have
performed local side effects; the agent must retry it explicitly. Non-interactive
runs auto-deny without opening a card or waiting for input.

The sidecar records denials in a fixed-size tmpfs, so it keeps that history
bounded: a sandbox can request an unlimited number of unique hosts, and a full
tmpfs would stop both denial recording and approval handling. Once the limit is
reached it drops denials that were superseded by another approval card, then
trims resolved history — ordered by when each decision was applied, so a card
answered just now is kept — to leave room for pending approvals. A card that is
currently awaiting a decision is never dropped, so a burst of unanswered cards
can exceed the limit, but reaching that needs one poll per tool call rather
than a flood. Persisted request fields are truncated (the method to 16
characters), so the row limit also bounds the bytes on disk. Recording is best
effort: if the policy database cannot be read or written, the request is still
denied with the policy message instead of the connection being closed. A failed
policy lookup denies without recording, so a transient database error cannot
create an approval card for a destination that already holds a grant.

The sidecar rejects hostnames that policy does not allow before DNS resolution;
allowed hostnames that resolve to loopback, private, link-local, multicast,
IPv6 ULA/site-local, or cloud metadata destinations are rejected and can never
be approved. This screening also unwraps IPv6 spellings that carry an IPv4
destination — IPv4-mapped, 6to4, NAT64 (`64:ff9b::/96`), IPv4-translated
(`::ffff:0:0:0/96`), and the deprecated IPv4-compatible form — and judges the
embedded IPv4 address, while NAT64 spellings of public IPv4 targets stay
reachable. The RFC 8215 local-use translation prefix (`64:ff9b:1::/48`) is
rejected explicitly. Operator-defined NAT64 prefixes outside `64:ff9b::/96`
are not recognized.
Raw TCP/UDP, Git-over-SSH, and other non-HTTP protocols remain unavailable in
restricted modes.

Restricted modes currently require the local Docker backend and Docker Engine
28 or newer. They fail closed on Apple Container, provisioner mode, and older
engines. DeerFlow applies Engine 28's isolated bridge gateway mode to both IPv4
and IPv6 so the sandbox cannot reach services bound to either host-side bridge
address. The sandbox, sidecar, internal network, and egress network carry a
digest of the effective policy, proxy source, and image reference; startup and
reconciliation destroy and recreate a persisted resource set when that identity
or its required network properties no longer match. Docker sandboxes in every
mode also carry stable identity and mode labels. After a Gateway restart,
changing between `open` and a restricted mode is therefore reported as an
incompatible persisted sandbox and replaced only after the normal ownership,
orphan-grace, and teardown fences. Unlabelled open containers from older
DeerFlow versions are recognized when they use the configured image and retain
their published API port. Docker Desktop is detected
from the daemon, not the Gateway process, so Docker-outside-of-Docker deployments
handle its synthetic DNS range correctly. The policy sidecar publishes only its
fixed sandbox-API relay back to the Gateway; the sandbox API itself is not
published. DeerFlow generates a separate relay token for each sandbox, requires
it on every new relay connection, reconstructs it from Docker during discovery,
and injects it only into Gateway control-plane clients. The token is excluded
from `SandboxInfo` serialization, representations, and command logs.
Mirror or digest-pin `network.proxy_image` in production environments that
require supply-chain pinning.

#### Sandbox container network exposure and hardening

The sandbox HTTP API (`/v1/shell/*` and friends) has no authentication: anyone who can reach a published sandbox port can execute arbitrary commands in that sandbox. For bare-metal Docker sandbox runs that use localhost, DeerFlow binds the sandbox port to `127.0.0.1` so it is not exposed on other host interfaces. For Docker-outside-of-Docker deployments that connect through `host.docker.internal`, the port is bound to the address that hostname actually resolves to — the daemon's `host-gateway-ip` mapping (customizable, possibly IPv6) — so the published port and the address the gateway connects to always match, and the port is no longer published on external network interfaces (previously it was bound to `0.0.0.0`). On Docker Desktop, resolving `host.docker.internal` yields an internal VM gateway address that the host OS cannot bind; because Docker Desktop forwards `host.docker.internal` to host loopback, DeerFlow defaults to `127.0.0.1` for `host.docker.internal` on Desktop daemons. Custom non-loopback sandbox hosts continue to bind their resolved address. If resolution fails, the Docker default bridge gateway (via `docker network inspect bridge`, falling back to `172.17.0.1`) is used as a best-effort bind and a warning is logged. Set `DEER_FLOW_SANDBOX_BIND_HOST` explicitly if your deployment needs a different bind address; setting it to `0.0.0.0` restores the legacy broad bind, which re-exposes the unauthenticated exec API on every interface and should be paired with an external firewall.

Local Docker sandbox containers are also hardened by default: all Linux capabilities are dropped (`--cap-drop=ALL`) except a five-capability compatibility allowlist — `CHOWN`, `FOWNER`, `SETUID`, `SETGID`, and `DAC_OVERRIDE` — while privilege escalation across exec stays blocked with `no-new-privileges` and CPU/memory/PID resources are bounded. `CHOWN`/`SETUID`/`SETGID` support the runtime user handoff and `DAC_OVERRIDE` supports the root nginx master's writes to gem-owned logs. `FOWNER` is specifically required by the newer AIO 1.11.x startup path (regression-tested against the recommended 1.11.0 image), which runs `chmod /run/user/1000` after capabilities are dropped. Images that do not perform that `chmod` do not need `FOWNER`; DeerFlow deliberately does not guess a smaller set from mutable tags, digests, or arbitrary custom images, so the default compatibility allowlist remains version-agnostic.

A custom image that is already fully initialized as a non-root user and needs none of those compatibility capabilities should set `DEER_FLOW_SANDBOX_IMAGE_STARTUP_CAPS=0` to drop the whole set. This is an all-or-nothing opt-out, not a per-capability selector: an older or custom root-initialized image that does not need `FOWNER` may still require `CHOWN`, `SETUID`, `SETGID`, or `DAC_OVERRIDE` and should therefore leave the compatibility set enabled. Retained capabilities remain available for the container's lifetime and can let sandboxed code change ownership or mode on accessible bind-mounted paths, impersonate mounted-file UIDs/GIDs, or bypass discretionary access checks. `no-new-privileges` does **not** mitigate that existing-capability risk — it only blocks gaining new privileges across exec. One hardening knob is relaxed by default: the shipped AIO image runs with `seccomp=unconfined` because its Chromium browser does not start under Docker's default seccomp profile (syscall filtering is disabled — see the two seccomp variables below to change that). The following environment variables (set them in the gateway process, e.g. via `.env` loaded by docker-compose, or the gateway service `environment:`) tune or disable each knob:

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `DEER_FLOW_SANDBOX_BIND_HOST` | loopback (localhost or Docker Desktop with `host.docker.internal`) / host-gateway-ip / bridge gateway | Host interface for the sandbox `-p` publish. Must be an IP literal (bare or bracketed IPv6) or a hostname, which is resolved to an address first — Docker publish specs do not accept hostnames. `0.0.0.0` restores the legacy broad bind (risky). |
| `DEER_FLOW_SANDBOX_SECCOMP_UNCONFINED` | on | The shipped AIO image's Chromium browser does not start under Docker's default seccomp profile (see the upstream agent-infra sandbox FAQ), so `seccomp=unconfined` remains the default. Set to `0` to run with the built-in profile — passed explicitly as `seccomp=builtin`, so a daemon configured with a different default cannot weaken the opt-out — and only for images verified to start and pass browser checks with it. |
| `DEER_FLOW_SANDBOX_IMAGE_STARTUP_CAPS` | on | Keeps the five-capability compatibility set (`CHOWN`/`FOWNER`/`SETUID`/`SETGID`/`DAC_OVERRIDE`). `FOWNER` specifically covers the newer AIO 1.11.x startup `chmod /run/user/1000` path (tested with 1.11.0); images without that step do not need `FOWNER`, but DeerFlow does not infer per-image capability subsets from tags/digests/custom images. Set to `0` only for images that need none of the five — the switch drops the entire set. |
| `DEER_FLOW_SANDBOX_SECCOMP_PROFILE` | unset | Path to a custom seccomp profile (e.g. a restricted, Chromium-compatible one built from Docker's default plus the namespace syscalls Chromium needs). Takes precedence over the unconfined default. |
| `DEER_FLOW_SANDBOX_MEMORY` | `2g` | `--memory` limit per sandbox container. `0`/`none` disables the limit. |
| `DEER_FLOW_SANDBOX_CPUS` | `2` | `--cpus` limit per sandbox container. `0`/`none` disables the limit. |
| `DEER_FLOW_SANDBOX_PIDS_LIMIT` | `512` | `--pids-limit` per sandbox container (fork-bomb guard). `0`/`none` disables the limit. |
| `DEER_FLOW_SANDBOX_CONTAINER_USER` | unset (image default) | Passed through as `--user` (e.g. `1000:1000`). The default AIO image's user is upstream-controlled, so DeerFlow does not force one; set this only if you know your image's runtime user. |
| `DEER_FLOW_SANDBOX_NETWORK` | unset (daemon default network) | Legacy `open`-mode escape hatch passed through as `--network`. Prefer `sandbox.network` for managed isolation. `host`, `container:<name>`, and `none` are rejected at startup. Restricted modes ignore this variable and use their own per-sandbox internal network. |

These hardening flags are Docker-only; Apple Container (`container` runtime) keeps its previous, unhardened invocation and therefore supports only `network.mode: open`. On macOS, an `open` Gateway normally prefers Apple Container, but it keeps using Docker while the configured sandbox prefix has managed Docker sandboxes so startup reconciliation can safely replace resources left by a restricted-mode deployment before the runtime changes.

Kubernetes sandbox Pods created by the provisioner are hardened separately. The Pod sets `automountServiceAccountToken: false` and `enableServiceLinks: false`, so sandboxed code receives neither a ServiceAccount token nor same-namespace Service environment variables. DNS resolution is unchanged, and the API server's `KUBERNETES_*` link variables (including `KUBERNETES_SERVICE_HOST` and `KUBERNETES_SERVICE_PORT`) are still injected. A sandbox that needs a cluster endpoint must receive it explicitly through `sandbox.environment`. The sandbox container also sets `allowPrivilegeEscalation: false` and drops all Linux capabilities except the same five-capability compatibility allowlist used by the local Docker backend by default: `CHOWN`, `SETUID`, and `SETGID` support the root entrypoint's runtime-user handoff, `FOWNER` covers the AIO 1.11.x startup `chmod /run/user/1000`, and `DAC_OVERRIDE` lets the root nginx master write gem-owned logs. It still starts as root because the AIO image's entrypoint creates its runtime user, and the retained capabilities stay available for the container's lifetime, including the existing-capability risk noted for local Docker. The provisioner has no equivalent of `DEER_FLOW_SANDBOX_IMAGE_STARTUP_CAPS` or `DEER_FLOW_SANDBOX_CONTAINER_USER`: the Pod spec still requests this compatibility set for a custom non-root image, and an image that needs another capability requires a provisioner change; `allowPrivilegeEscalation: false` also makes the kernel ignore file capabilities, so a binary that relies on one (for example `cap_net_raw+ep`) cannot be restored through that allowlist. Because the container drops `NET_BIND_SERVICE`, a configured sandbox port below 1024 needs the Pod's unprivileged port floor at or below that port; the provisioner then sets the safe `net.ipv4.ip_unprivileged_port_start=0` sysctl on the Pod, so the server can bind it without the capability, matching Docker's default. A cluster that does not allow that safe sysctl rejects the Pod; it is in the kubelet's safe list since Kubernetes 1.22 and needs a kernel that provides it (Linux 4.11+ or a vendor backport). Ports at or above 1024 add no sysctl, so a secondary low port may fail if it falls below the runtime's effective `ip_unprivileged_port_start`: containerd 2.0 defaults that floor to 0 for CRI Pods, while older or differently configured runtimes may leave it at 1024. These Pods set no `seccompProfile`. When neither the Pod nor the container specifies a profile, the kubelet requests `Unconfined`; with `seccompDefault` enabled, it requests `RuntimeDefault`. `RuntimeDefault` may prevent the AIO Chromium browser from starting. Pod Security Admission does not choose a profile, but a `restricted` namespace rejects this Pod because it starts as root, adds capabilities, and sets no `seccompProfile`. This hardening applies only to Pods created after the change: existing sandbox Pods keep their original spec until they are recreated, and a provisioner that predates the change does not apply it.

Sandbox control-plane HTTP calls to loopback/private IPs, single-label cluster
hosts, and Docker/Podman internal hostnames bypass `HTTP_PROXY`/`HTTPS_PROXY`
inside the client. This prevents an inherited proxy from returning a misleading
502 for a healthy local sandbox. Externally hosted sandbox FQDNs and public IPs
continue to use the normal environment proxy configuration.

### AIO shell-session capacity

Each concurrently running native subagent uses one persistent AIO shell session.
The semver AIO images from `1.9.3` through `1.11.0` default
`MAX_SHELL_SESSIONS` to 10 and evict the oldest idle session when an eleventh is
created. If `subagent_runtime.max_running` is greater than nine, DeerFlow sets
the container limit to `max_running + 1`; the extra slot leaves room for the lead
agent's shell. This applies to both locally created containers and provisioner
Pods. Lower concurrency keeps the image's own default unchanged.

The separate `bash.exec` API uses its own `AIO_BASH_MAX_SESSIONS` pool rather
than `MAX_SHELL_SESSIONS`. DeerFlow nevertheless creates and closes an explicit
transient bash session around every env-bearing command, so request-scoped
secrets and completed command sessions are not retained.

You may set `sandbox.environment.MAX_SHELL_SESSIONS` explicitly. It must be a
positive integer at least as large as `subagent_runtime.max_running + 1`, or the
provider fails at startup with the conflicting values. The setting is applied
when a sandbox is created. Persisted local containers and provisioner Pods report
their effective value; DeerFlow replaces one whose capacity is below the current
requirement instead of reusing it. Reuse checks also apply when no explicit
override is needed for new containers: a previously configured lower limit must
still fit the current concurrency. The Gateway waits for existing ownership and
the orphan recovery grace before replacing an incompatible sandbox. A create
request that encounters a lower-capacity Pod returns HTTP 409 without deleting
it; a later acquisition can discover and replace it through that same ownership
check.

If a Service survives deletion of its old Pod, a later create repairs the
missing Pod. A failed capacity read other than a Pod-not-found response remains
an error and does not authorize replacement.

### Building a Custom AIO Sandbox Image

`AioSandboxProvider` talks to the sandbox container through the `agent-sandbox` SDK. The Dockerfile for the default `enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:latest` image is not part of this repository; DeerFlow treats that image as an upstream AIO sandbox runtime.

For persistent system or language dependencies, extend the published image and keep its startup command intact:

```dockerfile
FROM enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:latest

USER root
# Example user dependency; not required by DeerFlow itself.
RUN apt-get update \
    && apt-get install -y --no-install-recommends graphviz \
    && rm -rf /var/lib/apt/lists/*

# Example Python dependency for work done inside the sandbox.
RUN python -m pip install --no-cache-dir pandas

# Do not override ENTRYPOINT or CMD; keep the upstream sandbox server startup.
```

Use the custom image in local Docker or Apple Container mode with `sandbox.image`:

```yaml
sandbox:
  use: deerflow.community.aio_sandbox:AioSandboxProvider
  image: your-registry/your-aio-sandbox:tag
```

In provisioner mode, sandbox Pods are created by the provisioner service, so configure the provisioner `SANDBOX_IMAGE` environment variable instead of `sandbox.image`. See the [Provisioner Setup Guide](../../docker/provisioner/README.md#custom-sandbox-image).

If you rebuild the runtime from scratch instead of extending the published image, it must expose the same HTTP API used by `agent-sandbox`. DeerFlow currently depends on:

- `sandbox.get_context()`, including `home_dir`
- `shell.exec_command(...)`
- `bash.exec(...)` — only exercised for per-command environment injection (skills that declare `required-secrets`). The `/v1/bash/*` routes exist since upstream all-in-one-sandbox `1.9.3`; on older images (including a `latest` tag still frozen on the `1.0.0.x` line) DeerFlow fails fast with an actionable error instead of surfacing the raw 404. Pin `sandbox.image` to `1.9.3` or newer (e.g. `1.11.0`) and recreate the sandbox container to use `required-secrets` with the AIO sandbox.
- `file.read_file(...)`
- `file.write_file(...)`, including base64 writes for binary content
- streamed `file.download_file(...)`
- `file.glob_files(...)`
- `file.grep_files(...)`
- `file.list_path(...)`

Custom images must also keep these compatibility constraints:

- The container should listen on the configured sandbox port, `8080` by default.
- `/mnt/user-data` must remain writable because DeerFlow mounts thread workspace, uploads, and outputs there.
- `home_dir` comes from the sandbox context endpoint; do not assume DeerFlow hardcodes it.
- Shell command handling must remain compatible with serialized `exec_command` calls. DeerFlow serializes shell access on the host side to avoid corrupting the sandbox's persistent shell session.

### Skills

Configure the skills directory for specialized workflows:

```yaml
skills:
  # Gateway-visible source root (optional; see resolution order below)
  path: /custom/path/to/skills

  # Agent-facing POSIX path (default: /mnt/skills, including on Windows)
  container_path: /mnt/skills
```

#### Skills and sandbox paths

Choose paths from the filesystem of the process that reads them:

| Setting | Meaning |
| --- | --- |
| `skills.path` | Source directory read by the Gateway, containing `public/` and any legacy `custom/` skills. It is not the path the agent uses. |
| `skills.container_path` | Agent-facing skills root, normally `/mnt/skills`. DeerFlow prepares the enabled skill views beneath this root; do not add a second `sandbox.mounts` entry for skills. |
| `sandbox.mounts[].host_path` | Existing absolute source directory. With `LocalSandboxProvider`, it must be visible to the Gateway process. With local AIO Docker, it must be available to the Docker daemon creating the sandbox. |
| `sandbox.mounts[].container_path` | Absolute POSIX path used by agent tools, such as `/mnt/shared`, on every host OS. Local mode maps it to the source; AIO Docker bind-mounts the source there. |

Skills source resolution is: explicit `skills.path`, then `DEER_FLOW_SKILLS_PATH`,
then `<project-root>/skills`. The project root is `DEER_FLOW_PROJECT_ROOT` when
set, otherwise the Gateway process's working directory. Relative skill source
paths use that root, **not the directory containing `config.yaml`**. If the default
directory is absent, a source checkout also tries its repository `skills/`
directory. Use an absolute path to remove ambiguity; `~` is not expanded in
these path fields. Changing `skills.path` does not relocate per-user custom
skills, which live under `DEER_FLOW_HOME/users/<user-id>/skills/custom/`.

For a Gateway running directly on the machine with `LocalSandboxProvider`,
adapt the two source paths in this example to your platform:

```yaml
skills:
  path: /home/alice/deer-flow/skills
  container_path: /mnt/skills
sandbox:
  use: deerflow.sandbox.local:LocalSandboxProvider
  mounts:
    - host_path: /home/alice/data
      container_path: /mnt/shared
      read_only: true
```

| Gateway environment | Example `skills.path` | Example `sandbox.mounts[].host_path` |
| --- | --- | --- |
| Linux | `/home/alice/deer-flow/skills` | `/home/alice/data` |
| macOS | `/Users/alice/deer-flow/skills` | `/Users/alice/data` |
| Native Windows Python (including when launched from Git Bash) | `'D:/deer-flow/skills'` | `'D:/data'` |
| Linux Python inside WSL, using files on Windows drive D | `/mnt/d/deer-flow/skills` | `/mnt/d/data` |

Keep both `container_path` values unchanged. For example, an agent reads
`/mnt/shared/report.csv`; native Windows resolves that to `D:/data/report.csv`,
while WSL resolves it to `/mnt/d/data/report.csv`. WSL-native files can instead
use `/home/alice/...`. Native Windows paths can use forward slashes as above,
or single-quoted backslashes (`'D:\data'`). Plain, unquoted YAML scalars also keep
backslashes literal; only double-quoted scalars interpret backslash escapes.
These are path examples; the [local development prerequisites](../../docs/guide/deployment.md#option-2-local-development)
still apply, including the documented WSL limitations of the startup scripts.

**Gateway in Docker:** both bundled Compose files mount the repository's
`skills/` at `/app/skills` and set `DEER_FLOW_PROJECT_ROOT=/app`. Leave
`skills.path` unset, or use `/app/skills`. To use another host skills directory,
replace that Gateway volume's source and keep its container destination consistent
with `skills.path`; a host path such as `D:/deer-flow/skills` is not a path inside
the Linux Gateway container.

For local-sandbox custom directories, use the two-step [Gateway bind mount
example](#sandbox) above: Docker host directory → Gateway-visible `host_path` →
agent-facing `container_path`. In AIO Docker-outside-of-Docker mode, custom mounts
go directly from the Docker host to the sandbox: on a Linux Docker host,
`host_path: /srv/data` and `container_path: /mnt/shared` expose `/srv/data` there,
even if the Gateway sees the same directory at `/app/data`. Do not substitute
`/app/data` unless it is also the intended source on the Docker host. These local
mount examples do not configure Kubernetes PVCs or remote sandbox storage.

For the AIO provider (including the Kubernetes provisioner) and E2B,
`skills.container_path` is captured when the provider starts and must be one
canonical absolute, non-root POSIX path. Do not use redundant separators,
`.`/`..`, or a path that contains or sits below DeerFlow's reserved mounts
(`/mnt/user-data`, `/mnt/acp-workspace`, or `/mnt/integrations/lark-cli`).
Restart the Gateway after changing it so sandbox identities and mounts use the
same root. E2B also records the root in remote metadata and refuses to adopt a
VM created for another root.

**How Skills Work**:
- Public and legacy skills use the configured source root; user-installed custom skills use the per-user runtime directory above
- Each skill has a `SKILL.md` file with metadata
- Skills are automatically discovered and loaded
- Available in both local and Docker sandbox via path mapping

Skill installs and agent-managed skill writes also run through native deterministic SkillScan before the LLM scanner:

```yaml
skill_scan:
  enabled: true
```

Set `skill_scan.enabled: false` to disable only the deterministic analyzers. Safe archive extraction and the LLM-based skill scanner still run.

**Per-Agent Skill Filtering**:
Custom agents can restrict which skills they discover and activate by defining a `skills` field in their `config.yaml` (located at `workspace/agents/<agent_name>/config.yaml`):
- **Omitted or `null`**: Makes all globally enabled skills available (default fallback).
- **`[]` (empty list)**: Disables all skills for this specific agent.
- **`["skill-name"]`**: Makes only the explicitly specified skills available.

This field is a discovery and activation allowlist; a listed skill's `allowed-tools` frontmatter is compatibility metadata only and never filters the agent's tools. Use `tool_groups` to define the agent's baseline tools.

The same semantics apply to `subagents.agents.<name>.skills` and `subagents.custom_agents.<name>.skills`: omitted or `null` exposes all enabled skills, `[]` exposes none, and a list limits discovery and activation. A skill's `allowed-tools` declaration never removes baseline tools; it is compatibility metadata for other agent frameworks.

`LocalSandboxProvider` applies this view through the workspace file tools and
managed virtual path mappings. Use AIO, provisioner or E2B for workflows that
also require shell commands.

### Title Generation

Automatic conversation title generation:

```yaml
title:
  enabled: true
  max_words: 6
  max_chars: 60
  model_name: null  # null = fast local fallback; set a model name to use LLM title generation
```

### GitHub API Token (Optional for GitHub Deep Research Skill)

The default GitHub API rate limits are quite restrictive. For frequent project research, we recommend configuring a personal access token (PAT) with read-only permissions.

**Configuration Steps**:
1. Uncomment the `GITHUB_TOKEN` line in the `.env` file and add your personal access token
2. Restart the DeerFlow service to apply changes

## Environment Variables

DeerFlow supports environment variable substitution using the `$` prefix:

```yaml
models:
  - api_key: $OPENAI_API_KEY  # Reads from environment
```

**Common Environment Variables**:
- `OPENAI_API_KEY` - OpenAI API key
- `ANTHROPIC_API_KEY` - Anthropic API key
- `DEEPSEEK_API_KEY` - DeepSeek API key
- `MIMO_API_KEY` - Xiaomi MiMo API key
- `NOVITA_API_KEY` - Novita API key (OpenAI-compatible endpoint)
- `OPPER_API_KEY` - Opper API key (OpenAI-compatible endpoint)
- `NVIDIA_API_KEY` - NVIDIA API key for hosted or self-hosted NIM endpoints
- `TAVILY_API_KEY` - Tavily search API key
- `BRAVE_SEARCH_API_KEY` - Brave Search API key for `web_search` and `image_search`
- `SERPER_API_KEY` - Serper (Google Search/Images API) key for `web_search` and `image_search`
- `SERPER_BASE_URL` - Optional operator-controlled Serper-compatible base URL for both tools; each tool's `base_url` takes precedence. The provider key is sent to the configured host in `X-API-KEY`, never a query parameter. See [Serper endpoints](#serper-endpoints).
- `EXA_API_KEY` - [Exa](https://exa.ai) key for `web_search` and `web_fetch`
- `EXA_BASE_URL` - Optional operator-controlled Exa-compatible base URL for both Exa tools; each tool's `base_url` takes precedence. See [Exa endpoints](#exa-endpoints).
- `SERPLY_API_KEY` - [Serply](https://serply.io) key for `web_search` (Google Search, plus Google News and Google Scholar via `vertical`)
- `GROUNDROUTE_API_KEY` - GroundRoute meta-search API key for `web_search` and `web_fetch` (routes across Serper, Brave, Exa, Tavily, Firecrawl, Perplexity with gain-share pricing)
- `SOFYA_API_KEY` - [Sofya](https://sofya.co) key for `web_search` and `web_fetch`
- `SPECSTREAM_API_KEY` - [SpecStream](https://specstream.ai) key for `web_search` and `web_fetch`
- `UNBROWSE_API_KEY` - [Unbrowse](https://unbrowse.ai) key for `web_fetch`
- `YDC_API_KEY` - You.com Search API key for `web_search` (optional: without it the provider uses You.com's keyless free-tier endpoint)
- `BROWSERLESS_TOKEN` - Browserless token for `web_fetch` (Browserless provider) and `web_capture`, sent as the `token` query parameter (required by Browserless Cloud and by a self-hosted instance started with `TOKEN`)
- `DEER_FLOW_PROJECT_ROOT` - Project root for relative runtime paths
- `DEER_FLOW_CONFIG_PATH` - Custom config file path
- `DEER_FLOW_EXTENSIONS_CONFIG_PATH` - Custom extensions config file path
- `DEER_FLOW_EXTENSIONS_DIR` - Persistent directory for runtime-installed extensions. When set, `deerflow extensions install` writes there instead of the checkout's dependency files and `config.yaml`. See [Runtime-installed extensions](../../docs/guide/deployment.md#runtime-installed-extensions)
- `DEER_FLOW_HOME` - Runtime state directory (defaults to `.deer-flow` under the project root)
- `DEER_FLOW_CREDENTIALS_KEY` - At-rest encryption key(s) for stored credentials; comma-separate to rotate. See [Credentials encryption key](#credentials-encryption-key-deer_flow_credentials_key)
- `DEER_FLOW_SKILLS_PATH` - Skills directory when `skills.path` is omitted
- `GATEWAY_ENABLE_DOCS` - Set to `false` to disable Swagger UI (`/docs`), ReDoc (`/redoc`), and OpenAPI schema (`/openapi.json`) endpoints (default: `true`)

Search, fetch and capture providers treat an example value that `.env.example` ships (such as `your-jina-api-key`, matched exactly) as unset, in `config.yaml` and in the environment alike: a keyless provider such as the Jina Reader uses its free tier, and a provider that needs a key reports it missing. Any other value is sent as written, so a self-hosted token you chose keeps working. Browserless reads `BROWSERLESS_TOKEN` only when its `token` field is omitted, so a blank or placeholder `token` is not replaced by the variable. `make doctor` applies the same rules and names the variable or field that still holds a placeholder, including `JINA_API_KEY` and `YDC_API_KEY` for the keyless providers.

## Backend dotenv selection

Set `DEER_FLOW_ENV_FILE` in the backend process environment **before startup**
to load one explicit UTF-8 dotenv file instead of default dotenv discovery.
Use an absolute path for launches from unrelated directories. Relative paths
are resolved against the backend process working directory, not the YAML file,
project root or this documentation's directory. No automatic `ENV` profile
naming or config-relative dotenv lookup is added.

Existing process variables, including empty values, take precedence. An unset
selector keeps the existing default lookup; a set but empty selector, missing
file, directory or unreadable file raises an actionable startup error without
printing file contents. An empty **file** is valid and loads no defaults.
Explicit selection also raises when `PYTHON_DOTENV_DISABLED` is `1`, `true`,
`t`, `yes` or `y` (case-insensitive), even for an empty file. Unset either option
to resolve the conflict. Without a selector, python-dotenv's normal disable
behavior is unchanged. Restart after changing the selector or file contents.

`DEER_FLOW_CONFIG_PATH` continues to select YAML independently. For example,
from `backend/`:

```bash
DEER_FLOW_ENV_FILE=/srv/deer-flow/stage.env DEER_FLOW_CONFIG_PATH=/srv/deer-flow/stage.yaml make gateway
```

This option covers backend Python startup (including auth and `debug.py`). It
does not change shell launcher, Docker Compose or frontend dotenv handling;
values already injected by those layers remain process variables and win.
For containers, explicitly pass the selector and mount the selected file at a
container-visible path. Database, runtime-home, storage and tenant isolation
must be configured separately; selecting a dotenv file does not provide them.


## Production Compose env files

Set `DEER_FLOW_COMPOSE_ENV_FILE` in the launcher environment to select a
production dotenv file for `make up`, `make down`, and direct
`./scripts/deploy.sh build|start|down` calls:

```bash
DEER_FLOW_COMPOSE_ENV_FILE=/srv/deer-flow/stage.env make up
```

Relative paths are resolved from the checkout root. The production launcher
passes the same file to Compose's `--env-file`, the Gateway and provisioner
`env_file` entries, the secret-resolution probe, and optional build-extra
discovery. It never sources the file as shell code. An explicit missing,
directory, or unreadable selector fails before Docker is invoked for startup
or build. `make down` can still stop the stack if the selected file was removed.
An unset or empty selector preserves the optional repo-root `.env` default.

For direct Compose calls, use an absolute path and provide both selectors:
`--env-file` controls interpolation; service `env_file` controls container
variables.

```bash
DEER_FLOW_COMPOSE_ENV_FILE=/srv/deer-flow/stage.env \
  docker compose --env-file /srv/deer-flow/stage.env \
  -f docker/docker-compose.yaml config
```

Existing shell variables retain Compose's precedence. Set
`DEER_FLOW_CONFIG_PATH`, `DEER_FLOW_EXTENSIONS_CONFIG_PATH`, and
`DEER_FLOW_HOME` in the shell or in the selected file when choosing different
configuration and state locations; unset, they default to the checkout's
`config.yaml`, `extensions_config.json` and `backend/.deer-flow`. The launcher
creates the runtime home, persists generated secrets there and seeds missing config
files before Compose runs, so it reads these keys the way Compose does and
exports the absolute paths. It resolves a relative path from the checkout root;
direct Compose calls would resolve it from `docker/`. This is a production
Docker file-selection option. `make start` uses
the local
`serve.sh --prod` launcher, and `make docker-*` uses Docker development; those
commands keep their repo-root `.env` handling.
`frontend/.env`, project/container names, database separation, and tenant
isolation are not changed. Stop an existing stack before switching its profile.
Keep credential-bearing profiles outside the checkout or in local Git exclusions.
`DEER_FLOW_ENV_FILE` remains the separate backend Python dotenv selector.

## Configuration Location

The configuration file should be placed in the **project root directory** (`deer-flow/config.yaml`). Set `DEER_FLOW_PROJECT_ROOT` when the process may start from another working directory, or set `DEER_FLOW_CONFIG_PATH` to point at a specific file.

## Configuration Priority

DeerFlow searches for configuration in this order:

1. Path specified in code via `config_path` argument
2. Path from `DEER_FLOW_CONFIG_PATH` environment variable
3. `config.yaml` under `DEER_FLOW_PROJECT_ROOT`, or under the current working directory when `DEER_FLOW_PROJECT_ROOT` is unset
4. Legacy backend/repository-root locations for monorepo compatibility

### Verify the local configuration

After installing the backend dependencies and any extras required by your
configuration, run this command from the repository root:

```bash
uv run --no-sync --project backend python -c "from deerflow.config import get_app_config; get_app_config(); print('Configuration loaded')"
```

`--project backend` selects the installed backend environment while preserving
the working directory for relative paths. `--no-sync` retains installed extras.

## Security Notes
### Sandbox Isolation and the Docker Socket (DooD)

DeerFlow executes agent-generated shell/code through a configurable sandbox
(`sandbox.use` in `config.yaml`). The isolation guarantees differ by mode, and
one mode requires mounting the host Docker socket. Understand the trade-offs
before exposing an instance to untrusted input.

| Mode | `config.yaml` | Host Docker socket | Isolation |
|------|---------------|--------------------|-----------|
| `local` (default) | `deerflow.sandbox.local:LocalSandboxProvider` | Not mounted | Workspace file operations use the Gateway filesystem and configured mounts. |
| `aio` (pure DooD) | `deerflow.community.aio_sandbox:AioSandboxProvider` (no `provisioner_url`) | **Mounted** (opt-in overlay) | Sandbox containers are started via the host Docker daemon. |
| `provisioner` (Kubernetes) | `AioSandboxProvider` + `provisioner_url` | Not mounted | Sandbox pods are created through the provisioner's K8s API over HTTP. Strongest isolation. |

#### The Docker socket is host root

Mounting `/var/run/docker.sock` into a container grants that container
**root-equivalent control of the host**: anything able to reach the socket can
start a new container that bind-mounts the host filesystem and escape. This
matters for DeerFlow because the gateway executes model-generated commands, so a
prompt injection or any in-container code-execution primitive could pivot to the
host through the socket.

To keep this off the default attack surface:

- The host Docker socket is **not** mounted by the default Compose stack. It is
  added only for `aio` mode through the opt-in `docker/docker-compose.dood.yaml`
  overlay, which `scripts/deploy.sh` and `scripts/docker.sh` append
  automatically when `detect_sandbox_mode()` returns `aio`.
- Prefer **provisioner/Kubernetes mode** for multi-tenant or internet-exposed
  deployments — it isolates sandboxes without handing the gateway the host
  daemon.
- If you must use `aio`/DooD, treat the host as part of the gateway's trust
  boundary: run it on a dedicated host, and consider a scoped Docker API proxy
  instead of the raw socket.

> Note: the gateway bind-mounts `$HOME/.claude` and `$HOME/.codex` (read-only)
> for CLI auto-auth in **all** modes. These hold long-lived CLI credentials;
> scope or omit them when the gateway runs untrusted workloads.

### CLI Credential Mounts (Claude Code / Codex / MiniMax Code)

DeerFlow can reuse your Claude Code / Codex CLI subscription login as a model
provider (`ClaudeChatModel`, the Codex provider) or for ACP agents that run the
CLI in-container. The Compose stack used to bind-mount the **entire** `~/.claude`
and `~/.codex` directories (read-only) into the gateway container in **every**
configuration — exposing not just credentials but full conversation history,
per-project session data, and global CLI config. A gateway compromise (prompt
injection, tool/MCP misuse, RCE) would leak all of it.

These directories are **no longer mounted by default**. Supply CLI credentials
with the least exposure that fits your setup:

| Need | How | Exposure |
|------|-----|----------|
| Claude model provider | env `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_AUTH_TOKEN` (via `.env`), or `CLAUDE_CODE_CREDENTIALS_PATH` → a single mounted `.credentials.json` | none / one file |
| Codex model provider | env `CODEX_AUTH_PATH` pointing at a single mounted `auth.json` | one file |
| ACP agent | the adapter's own auth — many ACP adapters take an env API key (e.g. `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`) and need no mount; use the opt-in `docker/docker-compose.cli-auth.yaml` overlay only if your adapter reads the full CLI config dir | none / full dir |

The Gateway credential loader checks environment variables **before** the
default credential files, so the env-token paths need no bind mount at all. ACP
adapters authenticate independently of DeerFlow via their own documented env —
for example the common `claude-code-acp` adapter starts as
`ANTHROPIC_API_KEY=… claude-code-acp` and honors `CLAUDE_CONFIG_DIR` to redirect
its config directory, so it needs no `~/.claude` mount at all. Prefer the
adapter's documented env auth, and reach for the
`docker-compose.cli-auth.yaml` overlay only as a fallback for an adapter that
genuinely reads the full CLI config directory.

An embedded `DeerFlowClient` uses the `acp_agents` settings it loaded at
construction for both the `invoke_acp_agent` tool and its system prompt.
After changing these settings, create a new client to pick up the new agent
list. Calling `reset_agent()` rebuilds the graph with the same client settings.

When calling `invoke_acp_agent` outside a LangGraph graph, pass a valid
`configurable.thread_id` to use the current user's thread workspace. Without
a thread ID, the process and its ACP session use the shared
`{base_dir}/acp-workspace/` directory.

MiniMax Code is a native ACP agent, so it does not need an adapter. For local
Gateway runs, install it with `npm install --global @minimax-ai/code`, run
`mcode login`, and configure `acp_agents.mcode` with `command: mcode` and
`args: ["acp"]`. The executable and its authenticated runtime must be available
inside the Gateway environment; a host-only installation is not visible to a
Docker container. DeerFlow forwards enabled MCP servers to the MCode session.
Leave `auto_approve_permissions` disabled for untrusted tasks, and enable it
only when the agent is expected to edit files or run commands for a trusted
task.

Pi can run as an external coding agent through the community `pi-acp` adapter.
The adapter launches the separate `pi` executable, so install both packages in
the Gateway environment before starting DeerFlow. `pi-acp` currently requires
Node.js 22+ and pi 0.81.0+:

```bash
npm install --global @earendil-works/pi-coding-agent
npm install --global pi-acp
```

Configure pi's model provider and API key separately for the user that runs the
Gateway. For interactive providers, start `pi` in that same environment, then run
`/login` in Pi's terminal UI and select your provider. Alternatively, provide the
provider's documented environment variables. The `pi` executable and its credentials must
be available inside the Gateway container; installing or authenticating them
only on the Docker host is not sufficient.

```yaml
acp_agents:
  pi:
    command: pi-acp
    args: []
    description: Pi coding agent for repository tasks and code generation
    auto_approve_permissions: false
```

Node.js, `pi-acp`, and `pi` must be available on the Gateway process's `PATH`. When
the Gateway runs in Docker, install them inside the Gateway image or container.
Pi executes its filesystem and shell tools directly in its working environment.
`auto_approve_permissions` only controls permission requests sent through ACP;
leaving it disabled does not sandbox these direct operations. Run untrusted Pi
tasks in an independently isolated process, container, or VM with only the
required files, credentials, and network access. Keep
`auto_approve_permissions` disabled for untrusted tasks. Alternatively,
set `command: npx` and `args: ["-y", "pi-acp"]` to fetch the adapter on demand;
this requires `npx` on the Gateway's `PATH` and may require network access at
startup. Preinstalling the adapter lets deployment tooling control its version
without fetching it during an invocation.


## HITL Tool Approval

Set `hitl_approval.enabled: true` to gate bound tools immediately before execution.
The default is disabled for existing installations. When enabled, unknown tools,
file writes, shell commands, and both personal and deployment MCP tools are
reviewed. Concrete host read/navigation tools can run directly; an MCP server's
read-only annotation never grants permission.

```yaml
hitl_approval:
  enabled: true
  default_mode: ask
  allowed_modes: [ask, auto]
  review_unknown_tools: true
  tools: []
  allow_tools: []
  deny_tools: []
  always_ask_tools: []
  reviewer_model: null
  reviewer_timeout_seconds: 30
  reviewer_max_input_bytes: 65536
  max_payload_bytes: 524288
  child_approval_timeout_seconds: 300
  non_interactive: deny
  max_actions: 32
```

| Mode | Behavior |
| --- | --- |
| `ask` | Present an approval card for operations requiring review. |
| `auto` | Independently assess the concrete operation against user intent. Allow low/medium-risk authorized operations; ask for uncertainty or high risk; deny critical violations. |
| `full` | Skip individual approvals within mandatory deployment and account restrictions. |

Clients select `context.tool_approval_mode` per run from the operator's `allowed_modes`.
The default ceiling permits Ask and Auto. Full requires explicitly adding `full`
to that operator-owned list; the client selection is not persisted server-side
and cannot extend the ceiling. While the gate is enabled, a mode outside
`allowed_modes` is rejected with 422 `invalid_approval_mode`; while it is disabled,
such a mode is ignored. All paused calls can still be rejected while the gate is
disabled. The run that processes the rejection uses Ask for later calls, whatever
the selected or default mode, and denies the ones that need approval. The web
composer remembers the last selection per browser. If the policy no longer allows
it, the composer shows and sends `default_mode`, or the strictest allowed mode when
`default_mode` is more permissive than the selection.
This setting is separate from Flash/Thinking/Pro/Ultra. `deny_tools` blocks in
every mode. `always_ask_tools` requires a human in every mode and cannot receive
a chat grant. Uninspectable tool implementations cannot receive chat grants.
Implementation fingerprints include both execution callables and their callable
adapters, so changing an asynchronous implementation requires fresh approval. `allow_tools` is an explicit operator exception. `tools` adds
otherwise routine tools to review; disabling `review_unknown_tools` restores a
selected-tool policy. These are trusted deployment settings, never model output.

Auto uses a separate, tool-free model invocation. `reviewer_model` names an
existing configured profile; null reuses the effective execution profile. No new
provider or credentials are required. Review input contains original user intent,
tool identity/schema, and complete arguments, treating tool material as untrusted
data. Reviewer callbacks cannot enter the Agent message stream; the host records
its token usage. Each review adds model latency and usage. Invalid output,
timeout, provider failure, or oversized input requests human approval. In an
unattended run these outcomes deny execution. Model review supplements the host's
rules and sandbox; it is not a security isolation boundary.

Cards show complete arguments and support approve, reject with a reason, edit
and approve, or allow the exact operation for this chat. Edits are validated
against the public tool schema and rerun through mandatory authorization. Injected
runtime fields cannot be edited. Grants bind owner, thread incarnation, tool
implementation/schema/connection, arguments, and policy. A changed MCP connection
requires fresh approval. Revoke grants from the Tool permissions menu. SQL-backed
deployments persist grants; memory-only deployments keep them for the process.

Root pauses use native checkpoints and block fresh runs until resolved. Native
parallel interrupts resume by their individual IDs; decisions cannot approve a
stale proposal. Root pauses have no time expiry; policy/tool changes fail closed,
and disabling the feature still permits the existing all-reject escape hatch.
The full card must fit `max_payload_bytes`; oversized cards deny execution rather
than hiding part of the operation. `max_actions` bounds calls in a model turn;
zero removes that count limit.

Delegated calls use an owner-scoped live approval endpoint and suspend the original
child invocation. The wait expires after `child_approval_timeout_seconds`, or the
child's execution deadline if earlier. Cancellation, lost run ownership and worker
restart invalidate pending child approvals; they do not replay the delegated task.
The UI polls pending child cards while the parent is active. Authenticated session
ownership is required to answer these cards. Requests and audit records are deleted
with their thread. Scheduled, webhook and other unattended origins cannot open a
human wait. The legacy `non_interactive: allow` explicitly bypasses Ask for those
root runs; it never overrides mandatory deny/ask rules, Auto uncertainty, or an
unresumable child.

Approval permits an execution attempt. Guardrails, read-before-write rules,
sandbox restrictions and tool-account authorization still run afterward.


## Computer Use

Optional, per-thread desktop automation sidecar. Disabled by default and hot-reloadable.
Requires `hitl_approval.enabled: true`, `computer_session_start` in `hitl_approval.always_ask_tools`
(plus `computer_install` when `local_driver.allow_agent_install: true` and `computer_type_secret` when
`secrets` is not empty), and a single Gateway process.
See [Computer Use](../../docs/guide/computer-use.md) for setup, backends, takeover flow, and licences.

| Field | Default | Constraints |
| --- | --- | --- |
| `computer_use.enabled` | `false` | Boolean; disabled by default |
| `computer_use.backend` | `"remote_cua"` | `"remote_cua"` or `"local_cua_driver"` |
| `computer_use.idle_timeout_seconds` | `900` | Integer `60`–`3600` (booleans rejected) |
| `computer_use.lease.default_ttl_minutes` | `15` | Integer `1`–`60`, must not exceed `max_ttl_minutes` |
| `computer_use.lease.max_ttl_minutes` | `60` | Integer `1`–`60` |
| `computer_use.observation.max_frames` | `2` | Integer `1`–`2` |
| `computer_use.observation.max_text_chars` | `12000` | Integer `1000`–`60000` |
| `computer_use.observation.max_elements` | `250` | Integer `1`–`2000` |
| `computer_use.observation.max_image_dimension` | `1280` | Integer `256`–`2048` |
| `computer_use.stream.enabled` | `true` | Boolean |
| `computer_use.stream.frame_interval_ms` | `1000` | Integer `200`–`5000` |
| `computer_use.stream.max_image_dimension` | `1280` | Integer `256`–`2048` |
| `computer_use.remote.base_url` | `null` | HTTP(S) base URL without credentials, query, fragment, or whitespace |
| `computer_use.remote.token` | `null` | `SecretStr`; supports `$ENV_VAR` resolution and support-bundle redaction |
| `computer_use.remote.timeout_seconds` | `30` | Finite float `> 0` and `<= 120` (booleans rejected) |
| `computer_use.remote.allow_insecure_http` | `false` | Boolean; allow non-loopback plain HTTP only on trusted private networks |
| `computer_use.local_driver.allow_agent_install` | `false` | Boolean; exposes approval-gated `computer_install` only in single-user local mode |
| `computer_use.local_driver.apps` | `[]` | List of `{bundle_id}` or `{executable}` (exactly one non-empty; `executable` must be an absolute path) |
| `computer_use.secrets` | `{}` | Up to 32 entries mapping a reference name (letters, digits, `_`, `.`, `-`; 1–64 characters) to a bare environment variable name, never `$NAME`; exposes approval-gated `computer_type_secret` when not empty |


## Web tool replay cache and singleflight

Optional in-flight request coalescing and deterministic SQLite snapshot replay
for `group: web` tools (`web_search`, `web_fetch`), primarily intended for
deterministic A/B harness evaluations (such as Candle) and offline debugging.
Disabled by default and hot-reloadable on subsequent tool assemblies.

```yaml
web_cache:
  mode: live                    # live | record | record_or_replay | replay_only
  singleflight: false           # opt-in coalescing within the same isolation scope
  scope: null                   # explicit non-secret isolation namespace
  payload_class: recorded       # recorded | sanitized | synthetic
  db_path: web_replay_cache.db  # relative to DEER_FLOW_HOME unless absolute or ':memory:'
  ttl_seconds: null             # positive finite seconds or null for frozen snapshots
```

| Field | Default | Constraints |
| --- | --- | --- |
| `web_cache.mode` | `"live"` | `"live"`, `"record"`, `"record_or_replay"`, or `"replay_only"` |
| `web_cache.singleflight` | `false` | Boolean; disabled by default; coalesces only within the same isolation scope and credential/header boundary |
| `web_cache.scope` | `null` | Non-empty printable non-secret namespace (`<= 128` chars) or `null` |
| `web_cache.payload_class` | `"recorded"` | `"recorded"` (not CI-shareable), `"sanitized"`, or `"synthetic"` |
| `web_cache.db_path` | `"web_replay_cache.db"` | Non-empty path (resolved under `DEER_FLOW_HOME` when relative) or `":memory:"` |
| `web_cache.ttl_seconds` | `null` | Finite float `> 0` or `null` (booleans rejected) |

### Isolation, fail-closed replay, and payload security

- **Explicit isolation namespace:** Caching and singleflight require an
  established non-secret `scope` (configured `web_cache.scope`, programmatic
  `web_replay_session(scope=...)`, or a verified host runtime user identity).
  When no scope can be established, or when callers pass per-request
  `Authorization` / `Cookie` headers or differing credentials inside the same
  scope, live/record modes bypass caching and coalescing and `replay_only`
  fails closed with `WebReplayCacheMissError`. Non-secret response-affecting
  headers (such as `Accept-Language`) stay in the canonical cache key so
  divergent requests never collide.
- **Fail-closed frozen snapshots:** Every snapshot carries a versioned
  `web_replay_manifest` (`schema_version`, `format_id`, `payload_class`,
  `experiment_id`, `created_at`). `replay_only` opens SQLite in read-only URI
  mode without creating missing files and fails closed on missing entries,
  missing scopes, or schema version mismatches (`WebReplaySchemaMismatchError`).
- **Payload security & retention:** Queries, URLs, fetched HTML/text, and
  provider artifacts can contain sensitive or identifying data even though
  credentials (`api_key`, `token`, `authorization`, `cookie`, `proxy`) are
  stripped from keys and metadata. Do not automatically upload `recorded`
  snapshots as public CI artifacts — default CI suites to `synthetic` or
  explicitly `sanitized` fixtures (`manifest()["is_ci_shareable"]`), enforce
  owner-only permissions (`0o600` on POSIX), and apply bounded retention
  (`ttl_seconds` + `purge_expired_sync()` / deleting throwaway DBs).
- **Programmatic & env overrides:** Evaluation harnesses (e.g. Candle) can
  either set `DEER_FLOW_WEB_CACHE_MODE`, `DEER_FLOW_WEB_CACHE_SINGLEFLIGHT`,
  `DEER_FLOW_WEB_CACHE_SCOPE`, `DEER_FLOW_WEB_CACHE_PAYLOAD_CLASS`,
  `DEER_FLOW_WEB_CACHE_DB`, and `DEER_FLOW_WEB_CACHE_TTL_SECONDS`, or enter
  `web_replay_session(...)` / `aweb_replay_session(...)` per experiment without
  mutating global `AppConfig`.


## Best Practices

1. **Place `config.yaml` in project root** - Set `DEER_FLOW_PROJECT_ROOT` if the runtime starts elsewhere
2. **Never commit `config.yaml`** - It's already in `.gitignore`
3. **Use environment variables for secrets** - Don't hardcode API keys
4. **Keep `config.example.yaml` updated** - Document all new options
5. **Test configuration changes locally** - Before deploying
6. **Use Docker sandbox for production** - Better isolation and security

## Troubleshooting

### "Config file not found"

Check `DEER_FLOW_CONFIG_PATH` first. If it points to a missing file, DeerFlow
raises `FileNotFoundError` even when the project root contains `config.yaml`.
Correct the path or unset the variable to restore automatic discovery.

From the repository root, print the absolute path of the selected file:

```bash
uv run --no-sync --project backend python -c "from deerflow.config.app_config import AppConfig; print(AppConfig.resolve_config_path().resolve())"
```

- Ensure `config.yaml` exists in the **project root** directory (`deer-flow/config.yaml`)
- If the runtime starts outside the project root, set `DEER_FLOW_PROJECT_ROOT`
- After correcting the path, [verify the local configuration](#verify-the-local-configuration).

### "Invalid API key"
- Verify environment variables are set correctly
- Check that `$` prefix is used for env var references

### "Skills not loading"
- Check that `deer-flow/skills/` directory exists
- Verify skills have valid `SKILL.md` files
- Check `skills.path` or `DEER_FLOW_SKILLS_PATH` if using a custom path

### "Docker sandbox fails to start"
- Ensure Docker is running
- Check port 8080 (or configured port) is available
- Verify Docker image is accessible

## Examples

See `config.example.yaml` for complete examples of all configuration options.
