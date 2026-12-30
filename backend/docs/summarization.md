# Conversation Summarization

DeerFlow includes automatic conversation summarization to handle long conversations that approach model token limits. When enabled, the system automatically condenses older messages while preserving recent context.

New checkpoints no longer use raw task-result or skill-read transcript content to derive durable context. The capture path consumes bounded structured metadata stamped on the corresponding `ToolMessage.additional_kwargs`; transcript text remains display/model content, not the state-capture protocol.

## Overview

The summarization feature uses LangChain's `SummarizationMiddleware` to monitor conversation history and trigger summarization based on configurable thresholds. When activated, it:

1. Monitors message token counts in real-time
2. Triggers summarization when thresholds are met
3. Keeps recent messages intact while summarizing older exchanges
4. Maintains AI/Tool message pairs together for context continuity
5. Stores the summary in `ThreadState.summary_text` and projects it through durable context data

Selected history is processed from oldest to newest in bounded text chunks.
Each call receives the preceding summary plus the next source fragment. Already
generated summaries, including legacy stored summaries and final model output,
use at most half the raw-input budget. Oversized summaries retain their head and
tail with an explicit `[summary shortened]` marker; selected raw history is never
shortened this way. Unused carry capacity is available to source text. A single oversized
message is split into contiguous fragments, including its middle. Input is
PII-redacted before splitting, then escaped before insertion into prompt blocks.
No human-anchor filter or successful "too long" placeholder can discard selected
source. Recent-message retention and AI/Tool partition boundaries stay unchanged.

State system messages, tagged dynamic-context reminders and the latest genuine
user request remain outside compression. If you quote a passage in chat or
attach context in a side chat, the reference stays with your current question
even when the retention cutoff falls between them. Earlier tool exchanges can
still be summarized. Once you ask a new question, the previous reference can
be summarized with its turn.

The summarizer copies native document `text`/`content` plaintext, title and context
in their original block order, before redaction and chunking. Nonempty string
titles and context are retained even when the source is opaque, absent or
malformed; unsupported source bodies are not stringified. A `content` source
contributes only direct strings and `text` blocks. Nested `document` blocks are
not traversed, including their metadata; recursive extraction is outside this
fix's scope. Compaction does not decode binary documents, fetch remote media or
change checkpoint content.

Only after all chunks succeed are hooks, the compaction event, history capture
and message replacement committed once. Any failed chunk leaves active history
unchanged; manual `/compact` reports generation failure. A pass processes at most
64 chunks, including cached chunks; hitting the limit also keeps original history.
For a stable thread identity, a cap breach starts a five-minute cooldown keyed
by user, thread, executor, opening source-message ID, prior summary and policy.
Further automatic or manual attempts make no summary-model calls during that
cooldown, even as history grows or middleware is rebuilt. A smaller source window,
new summary/window or changed policy (including a larger input budget) allows an
immediate retry. Warnings give the remaining delay and suggest increasing
`trim_tokens_to_summarize` within model capacity or reducing selected history.
The shared, locked cache keeps at most 128 hashed entries per process; eviction,
process restart or another worker can permit an independent attempt. It is not a
durable or distributed cost budget. Callers without a thread ID keep only the
per-pass limit. Other generation failures retain their existing retry behavior.
Configured/run-model fallback may make two candidate attempts per chunk, and SDK
retries are separate. This bounds middleware steps, not a monetary bill or deadline.
If the provider reports an output token limit, including native Ollama's
`done_reason: length`, the chunk's partial response is discarded and the run-model
fallback is tried when available. If no candidate produces a complete summary,
compaction preserves the active history.
For legitimate histories beyond this limit, increase the existing per-call budget
within the model's capacity or compact earlier. There is no new configuration.
Impossibly small budgets that cannot fit a nonempty marked carry or source fail
without eviction. `null` uses one unbounded input step and does not shorten carry.
This guarantees new source input coverage, not lossless summaries: bounding
already-compressed carry can omit earlier summarized facts.

Prefix selection expands a local window and then searches within it using the
actual token counter, avoiding repeated processing of the entire remaining source.
Warning diagnostics include numeric budget, carry and progress values, never text.

## Reuse and telemetry

The middleware keeps a bounded cache of exact rendered summary prompts and ordered
model candidate names whose first candidate returned the existing `summary_text`
unchanged. A repeated input reuses that summary through the normal compaction path
only if the current summary still matches the cached output. Responses from fallback
candidates are never cached, so reuse cannot suppress retries after a primary
invocation failure. Changed inputs, generation failures, and cache errors follow normal
generation. This optimization assumes a successful first candidate would return the
same result for identical input; stochastic model outputs can vary.

Each successful summary result emits a `middleware:summarize` journal event with
`action="summary_result"`. Its `changes` include:

- `noop`: the result is byte-identical to the previous summary.
- `llm_call_skipped`: every chunk in this pass came from the no-op cache.
- `summary_chars`: length of the new summary.
- `previous_summary_chars`: length of the previous summary, or `null` when there was none.
- `summarized_message_count`: messages folded into this summary.
- `call_count`: completed compaction passes, including cache reuse.
- `noop_count`: completed results identical to the previous summary.
- `skip_count`: completed results reused from the no-op cache.

The middleware's corresponding `summary_call_count`, `summary_noop_count`, and
`summary_skip_count` counters start at zero and are updated together under a lock.
Event counter snapshots include their own result and remain consistent during
concurrent compactions. Counters are cumulative across runs sharing that middleware
instance; concurrent journal events may arrive in a different order.

`call_count` is not an LLM request count: a pass can process multiple chunks and
try multiple candidates. Use per-call LLM journal events
for model usage and cost, and `skip_count / call_count` for the cache reuse rate.

## Todo reminders

Compaction filters rendered todo reminder snapshots (`is_todo_reminder_message`:
the provenance-stamped current format or a recognized pre-stamp rendering,
including the pre-#2907 truncated inside-block layout when `hide_from_ui` is
absent) after the trigger check and before selecting the retained tail. A
caller-supplied message that merely reuses `todo_reminder` in its name or hidden
flag remains conversation history, including hidden human-input replies carrying
a valid `human_input_response` and visible messages that explicitly set
`hide_from_ui` to `false`. Rendered reminders enter neither summary
generation/pre-compaction hooks nor retained messages, while `state["todos"]`
remains unchanged. Only a successful compaction commits the removal; no-op and
failure paths keep the original state. The following `TodoMiddleware.before_model`
rebuilds one reminder from current todos when no `write_todos` call is still
visible; empty todos need no reminder. Both automatic and manual compaction use
this shared preparation path. Coverage: `tests/test_todo_compaction.py`.
`todo_middleware.py::TODO_REMINDER_MESSAGE_NAME` owns the backend message name;
the producer, presence check, and compaction filter share it, and the filter only
removes messages carrying a middleware stamp or a verified pre-stamp rendering.
Its value remains `todo_reminder` for compatibility with the frontend's
hidden-message filtering.

## Configuration

Summarization is configured in `config.yaml` under the `summarization` key:

```yaml
summarization:
  enabled: true
  model_name: null  # null = summarize with the run's own model (see below); or name a lightweight model

  # Trigger conditions (OR logic - any condition triggers summarization)
  trigger:
    - type: tokens
      value: 4000
    # Additional triggers (optional)
    # - type: messages
    #   value: 50
    # - type: fraction
    #   value: 0.8  # 80% of model's max input tokens

  # Upper limit in tokens for fraction triggers (optional)
  max_trigger_tokens: null

  # Context retention policy
  keep:
    type: messages
    value: 20

  # Token trimming for summarization call
  trim_tokens_to_summarize: 4000

  # Custom summary prompt (optional)
  summary_prompt: null

  # Tool names treated as skill file reads for the durable skill_context channel
  skill_file_read_tool_names:
    - read_file
    - read
    - view
    - cat
```

### Configuration Options

#### `enabled`
- **Type**: Boolean
- **Default**: `false`
- **Description**: Enable or disable automatic summarization

#### `model_name`
- **Type**: String or null
- **Default**: `null`
- **Description**: Model to use for generating summaries.
  - **`null` (model ownership)**: summarize with the model the run actually executes with — the lead run's resolved model, a subagent's own model, or a thread's custom-agent model — **not** `config.models[0]`. This keeps compaction working on a run whose model is healthy even when `models[0]`'s provider is broken (expired key, quota, outage).
  - **Set to a model name**: that model generates summaries. If its provider fails, compaction **falls back to the run's own model** so a broken summary provider cannot disable compaction while a working model is available. Recommended to use a lightweight, cost-effective model like `gpt-4o-mini` or equivalent.
  - Ownership applies to all three paths — automatic lead compaction, subagent compaction, and manual `/compact`. Manual `/compact` resolves the run model with the same precedence as a normal run: the model selected for the request (`POST /api/threads/{id}/compact` body `model_name`, sent by the frontend from the composer's current model) → the thread's custom-agent model → the default. A whitespace-only summary response is treated as a generation failure (it is never committed as a valid empty summary).

#### `trigger`
- **Type**: Single `ContextSize` or list of `ContextSize` objects
- **Required**: At least one trigger must be specified when enabled
- **Description**: Thresholds that trigger summarization. Uses OR logic - summarization runs when ANY threshold is met.

**ContextSize Types:**

1. **Token-based trigger**: Activates when token count reaches the specified value
   ```yaml
   trigger:
     type: tokens
     value: 4000
   ```

2. **Message-based trigger**: Activates when message count reaches the specified value
   ```yaml
   trigger:
     type: messages
     value: 50
   ```

3. **Fraction-based trigger**: Activates when token usage reaches a percentage of the model's maximum input tokens
   ```yaml
   trigger:
     type: fraction
     value: 0.8  # 80% of max input tokens
   ```

   The percentage resolves from the **active run model's** declared
   `context_window`: the lead model selected for this run, the subagent's own
   model, or the model resolved for manual `/compact`. A separately configured
   `summarization.model_name` generates the replacement summary but never sizes
   the run model's context budget. Declare `context_window` on the run model's
   entry in `config.yaml`. Third-party OpenAI-compatible models carry no built-in
   capacity profile, so without a declared `context_window` the fraction clause
   is dropped with a warning at agent build. Any remaining absolute clauses
   (`tokens` / `messages`) keep working; without one, a trigger of 32000 tokens
   takes its place. Fraction-based `keep` uses the same run
   model profile and falls back to the documented message-count retention when
   that profile is unavailable.

**Multiple Triggers:**
```yaml
trigger:
  - type: tokens
    value: 4000
  - type: messages
    value: 50
```

#### `max_trigger_tokens`
- **Type**: Integer or null
- **Default**: `null` (`config.example.yaml` ships `160000`)
- **Description**: Upper limit in tokens for fraction triggers. Every model call sends the whole history again, so a model with a window of a million tokens would otherwise resend up to 800,000 of them per call. Triggers in `tokens` or `messages` do not use it.

With a limit, the trigger also leaves out the part of the window that is reserved for the
answer. That is the output cap the run asks for, `max_tokens` of the model entry or of the
custom agent's `model_settings`, or 10% of the window (at least 1,024 tokens) if neither
sets one. The [request guard](#token-limit-errors) drops old messages from a request that
is larger than the rest, so the summary has to come first. For example, `0.8` with a
window of 128,000 and `max_tokens: 32768` triggers at 80% of 95,232, which is 76,185
tokens. The remaining 20% are for the system prompt and the tool schemas. If they are
larger, the guard can still drop messages before a summary, above all when the provider
reports no token usage.

The less room `max_tokens` leaves, the more often a run is summarized. If that takes too
long, lower `max_tokens` or `keep`. If less than 20,000 tokens are left, the system prompt
and the tool schemas can take most of them. The trigger is then 32000 tokens, or the
fraction of the whole window if that is less.

With `null`, the fraction of the whole window alone decides.

#### `keep`
- **Type**: `ContextSize` object
- **Default**: `{type: messages, value: 20}`
- **Description**: Specifies how much recent conversation history to preserve after summarization.

**Examples:**
```yaml
# Keep most recent 20 messages
keep:
  type: messages
  value: 20

# Keep most recent 3000 tokens
keep:
  type: tokens
  value: 3000

# Keep most recent 30% of model's max input tokens
keep:
  type: fraction
  value: 0.3
```

#### `trim_tokens_to_summarize`
- **Type**: Integer or null
- **Default**: `4000`
- **Description**: Per-step raw-text budget shared by generated carry (at most half) and the next chronological source chunk. Only generated or legacy summaries may be shortened, with a visible marker; raw source is covered without elision. A pass is limited to 64 chunks, retaining original history on failure or limit exhaustion. Escaping, wrapper tags, prompt overhead and SDK retries remain outside this budget. Set to `null` for one unbounded input step with no carry shortening (not recommended for very long conversations).

#### `summary_prompt`
- **Type**: String or null
- **Default**: `null` (uses DeerFlow's built-in prompt)
- **Description**: Custom prompt template for generating summaries. The prompt should guide the model to extract the most important context.
- **Template syntax**: The value is a Python `str.format` template with one slot, `{messages}`, which receives the history selected for summarization. Literal braces must be doubled, so a JSON-shaped prompt is written `{{"summary": "..."}}`. Formatting and field-lookup errors skip automatic compaction without changing history or the previous summary. The warning includes `summary_prompt_hash`, matching the middleware's release-policy fingerprint, without logging the template or history. Manual `/compact` reports the existing summary-generation failure instead of treating the attempt as unnecessary compaction; its HTTP error status is unchanged.

#### `skill_file_read_tool_names`
- **Type**: List of strings
- **Default**: `["read_file", "read", "view", "cat"]`
- **Description**: Tool names treated as skill file reads when `DurableContextMiddleware` captures loaded skills into the checkpointed `skill_context` channel. A tool call is captured only when its name appears in this list and its target path is under `skills.container_path`. Set this list to `[]` to disable durable skill-reference capture.

Legacy `preserve_recent_skill_*` settings are no longer used. Loaded skill retention is handled by the durable `skill_context` reference channel instead of by preserving raw skill-read messages in the summarization window.

**Default Prompt Behavior:**
The built-in DeerFlow prompt extends LangChain's prompt and asks the model to:
- Extract highest quality/most relevant context
- Focus on information critical to the overall goal
- Avoid repeating completed actions
- Return only the extracted context
- Preserve current user requirements, literal approval phrases, conditions for acting, and later revisions
- Label retained decisions, preferences and recommendations inline in every section. For example, `[tool result] Recommended B` records a suggestion. Only an explicit user choice warrants `[user message] Chose B`.
- Carry the labels forward when summarizing again. Use `[source unclear]` when the source cannot be established, including from an older or shortened summary.

These labels describe conversation history, not authorization. A custom `summary_prompt` replaces the built-in prompt, including these instructions.

## How It Works

### Summarization Flow

1. **Monitoring**: Before each model call, the middleware counts tokens in the message history plus the existing `summary_text`, because both are projected into the next model request
2. **Trigger Check**: If any configured threshold is met, summarization is triggered
3. **Message Partitioning**: Messages are split into:
   - Messages to summarize (older messages beyond the `keep` threshold)
   - Messages to preserve (recent messages within the `keep` threshold)
4. **Summary Generation**: The model generates a concise summary of the older messages
5. **Context Replacement**: The message history is updated:
   - All old messages are removed
   - Recent messages are preserved
   - The generated prose summary is stored in `summary_text`
6. **AI/Tool Pair Protection**: The system ensures AI messages and their corresponding tool messages stay together. The slice sent to the summary model is paired the same way: a call with no result is marked as interrupted, and a result whose call is not in the slice is left out, so the summary reads the exchange that happened rather than a call that returned nothing or an output without a request. The checkpoint keeps the raw messages.
7. **Skill context channel**: Skill files read during the conversation (tool calls whose name is in `skill_file_read_tool_names` and whose path is under `skills.container_path`, narrowed to `.../SKILL.md`) are stamped with `skill_context_entry` metadata at the read-tool boundary, then captured by `DurableContextMiddleware` into the checkpointed `skill_context` channel as references: `name`, `path`, a one-line `description` parsed in-memory from the file's frontmatter, and `loaded_at`, deduped by path. They are rendered into the hidden durable-context data block as a compact "active skills" reminder that points at each `SKILL.md` for on-demand re-read, so which skills are active survives summarization without persisting or re-injecting the verbatim body. The channel keeps the most recently read skills (cap `_SKILL_CONTEXT_MAX_ENTRIES`; re-reading an existing skill refreshes its recency); sessions typically load only 1-3.

### Token Counting

- Uses approximate token counting based on character count
- For Anthropic models: ~3.3 characters per token
- For other models: Uses LangChain's default estimation
- For Chat Completions, automatic and manual compaction include replayed
  reasoning in the history and token-based retention estimates. The DeepSeek,
  MiMo, MiniMax and StepFun patched adapters replay only `reasoning_content`.
  With `VllmChatModel`, a non-null `reasoning` takes precedence over
  `reasoning_content`, even when empty. A LangChain v1 reasoning block is
  excluded from the estimate because Chat Completions drops it before replay.
  If bound model options select the Responses API, no Chat Completions replay
  cost is added. The summary prompt and its trimming budget stay unchanged.
- Can be customized with a custom `token_counter` function

### Message Preservation

The middleware intelligently preserves message context:

- **Recent Messages**: Always kept intact based on `keep` configuration
- **AI/Tool Pairs**: Never split - if a cutoff point falls within tool messages, the system adjusts to keep the entire AI + Tool message sequence together. A slice can still hold an unmatched call or result (an interrupted turn, or a result whose call an earlier compaction removed). The summary source then pairs each result with the call that issued it, marks an unanswered call as interrupted, and drops results whose call is not in the slice. State keeps the raw records for the next request, where `DanglingToolCallMiddleware` repairs them for the provider. When a provider reuses an id across turns, both readers keep a result with the turn that issued it: the request path assigns each result to the most recent turn that declared the id under the result's tool name, and the summary locks a name that selects exactly one earlier call when that lock keeps the maximum number of pairable outputs, closes each completed prefix in storage order when it also keeps that maximum, then assigns the remaining results with a maximum compatible matching that prefers named results, exact names and the latest declaration. An interrupted call therefore cannot borrow a later output, an unnamed sibling cannot displace an unambiguous match, and an appended later turn cannot change or reopen a pair completed earlier. The cutoff moves past a stored result rather than separating it from the call the owner rules assign it to, so neither the summary nor the retained tail sees half of a completed exchange. A partition made only of orphan results is compacted to a no-op summary without a model call. Both readers treat every producer fallback for an absent call id (`""`, `missing_id`, `missing_tool_call_id`, `missing-id` and `missing-tool-call-id`) as the same blank-id call. A call in `invalid_tool_calls` is labeled in the summary projection with its name and id while its malformed arguments and parser payload stay out, so a failed sibling no longer makes another call look both completed and failed and the summary does not recover rejected arguments from the parser error; the request path keeps the fuller diagnostic. A call stored only in the provider's legacy `additional_kwargs["tool_calls"]` is projected into the summary's structured calls so its result still has a visible issuer, while stored messages remain unchanged.
- **Durable context updates**: The hidden durable-context messages are append-only history, so compressing them would silently drop the summary, ledger and registry they carry. Compaction rescues the reconstructable tail instead: the last full `<durable_context_data>` block and every `<durable_context_update>` after it. The latest-refresh cutoff is applied after the summary-side and retained partitions are joined, so an obsolete update is removed even when both it and its replacement were due to survive. Ordinary messages keep their relative order. A full block is recognized from either plain text or restored text content blocks. Blocks a later full block supersedes are discarded as framework projections rather than retained or sent to the summary model as ordinary conversation, so obsolete values cannot be reintroduced by a generated summary.
- **Summary Format**: Summary prose is stored in `summary_text` and rendered into the hidden durable-context data block. That block is a frozen snapshot: rendered once per session into `ThreadState.durable_context_snapshot` and re-sent byte-identical while the authority contract, PII policy and current skill visibility are unchanged. A request with bound tools carries the authority contract from the first call, so a tool result that creates the first durable field mid-run (an artifact, a delegation, a skill read) leaves the system prompt unchanged; Anthropic rejects earlier thinking blocks when it changes. A tool-free thread has no authority contract until its first durable field appears; that first insertion is an intentional prompt-cache reset. The full-prefix guarantee applies only after the authority contract exists and remains stable, not across that first-use transition. Later changes to the summary (or to the ledger, skills, artifact registry or notes) ride one appended hidden message after the whole latest turn that supersedes the fields it restates. Static handling rules live in a separate system message; summary text and other user/tool/model-derived values stay in the lower-authority data message.
- **Replay boundaries** apply the current PII policy and skill-activation decisions to the frozen snapshot and every retained hidden update. This covers plain text, restored text blocks, and string blocks. Replay uses recorded section digests to identify renderer-owned material, so a matching Markdown heading in summary prose stays intact. Skill rows use escaped line breaks to preserve entry boundaries. For older multiline skill sections, replay retains entries it can match to the current allowed entries. The artifact and task-continuity switches also filter historical sections at request time. Checkpoints, message IDs, and the stored artifact registry stay intact. Enabling a policy or changing the visible contents can invalidate an older prompt prefix. For OpenAI Responses API continuations, a change to replayed durable content sends the projected history again. Unchanged replay keeps response chaining, and checkpoints retain their response IDs. Hidden updates do not start user turns. The snapshot channel and durable-message metadata markers are server-owned. External run and state writes reject the channel and strip the markers. Malformed restored shapes are rebuilt, and trusted checkpoint replay retains them. Values, node updates, checkpoints, tasks and debug streams filter the snapshot from state-bearing fields while preserving similarly named fields in application data.
  ```
  <durable_context_data>
  ## Conversation summary so far
  [Generated summary text]
  </durable_context_data>
  ```
- **Active goal**: When the thread has an active `/goal`, its objective opens the durable-context data block, inside an `<active_goal>` element, so compaction cannot take the goal away with the message that stated it. The system contract then ends with a static exception: the agent works toward that element as it would a request in a user message, with no system or developer authority, while every other field value stays data, as does any other text that calls itself a goal. The exception covers only the element at the start of the data message, by position. Within that message every other field value is HTML-escaped, so only the renderer can produce the element; in the lead agent chain the input and tool-result sanitizers also escape `<active_goal>` in user input and remote tool results. Only the objective is rendered, not the evaluator's counters. The exception clause is sticky: it stays in the contract while any rendered block still shows a goal element, so setting or clearing a goal does not move the coalesced system prompt twice.

## Best Practices

### Choosing Trigger Thresholds

The summary and the messages in `keep` count toward a token or fraction trigger. So do
the system prompt and the tool schemas when the provider reports the token usage of the
last request, and compaction cannot shrink those two. Keep the trigger well above the sum
of all four. Otherwise the next request is at the trigger again, and summarization runs
before nearly every model call.

1. **Token-based triggers**: Recommended for most use cases
   - Set to 60-80% of your model's context window
   - Example: For 8K context, use 4000-6000 tokens

2. **Message-based triggers**: Useful for controlling conversation length
   - Good for applications with many short messages
   - Example: 50-100 messages depending on average message length

3. **Fraction-based triggers**: Ideal when using multiple models
   - Automatically adapts to each model's capacity
   - Example: 0.8 (80% of model's max input tokens)

### Choosing Retention Policy (`keep`)

1. **Message-based retention**: Best for most scenarios
   - Preserves natural conversation flow
   - Recommended: 15-25 messages

2. **Token-based retention**: Use when precise control is needed
   - Good for managing exact token budgets
   - Recommended: 2000-4000 tokens

3. **Fraction-based retention**: For multi-model setups
   - Automatically scales with model capacity
   - Recommended: 0.2-0.4 (20-40% of max input)

### Model Selection

- **Recommended**: Use a lightweight, cost-effective model for summaries
  - Examples: `gpt-4o-mini`, `claude-haiku`, or equivalent
  - Summaries don't require the most powerful models
  - Significant cost savings on high-volume applications

- **Default**: If `model_name` is `null`, summarizes with the run's own model (not `models[0]`)
  - Keeps compaction working when `models[0]`'s provider is broken but the run's model is healthy
  - Good for simple setups; no separate summary provider to keep credentialed

### Optimization Tips

1. **Balance triggers**: Combine token and message triggers for robust handling
   ```yaml
   trigger:
     - type: tokens
       value: 4000
     - type: messages
       value: 50
   ```

2. **Conservative retention**: Keep more messages initially, adjust based on performance
   ```yaml
   keep:
     type: messages
     value: 25  # Start higher, reduce if needed
   ```

3. **Trim strategically**: Limit tokens sent to summarization model
   ```yaml
   trim_tokens_to_summarize: 4000  # Prevents expensive summarization calls
   ```

4. **Monitor and iterate**: Track summary quality and adjust configuration

## Troubleshooting

### Summary Quality Issues

**Problem**: Summaries losing important context

**Solutions**:
1. Increase `keep` value to preserve more messages
2. Decrease trigger thresholds to summarize earlier
3. Customize `summary_prompt` to emphasize key information
4. Use a more capable model for summarization

### Performance Issues

**Problem**: Summarization calls taking too long

**Solutions**:
1. Use a faster model for summaries (e.g., `gpt-4o-mini`)
2. Reduce `trim_tokens_to_summarize` to send less context
3. Increase trigger thresholds to summarize less frequently. If summaries follow
   each other after one or two model calls, the trigger is too close to what
   compaction cannot remove (see [thresholds](#choosing-trigger-thresholds))

### Token Limit Errors

**Problem**: Still hitting token limits despite summarization

When automatic compaction skips or its summary call fails, the original history
stays in place. That protects the conversation but can leave the next request
larger than the model's input window. DeerFlow handles that case at the model
boundary without changing stored history.

Before the call, `ContextBudgetMiddleware` estimates the request's token cost
and compares it with the model entry's `context_window`, less room for the
completion and provider framing. The estimate covers the request messages, the
static system prompt, and the bound tool schemas. When a prior assistant message
carries the provider's reported usage totals, the estimate is calibrated against
those totals (scaled up and clamped to 1.25×) so multibyte text that the raw
character estimate undercounts is caught before the provider rejects with a
400. If the request is over budget, the middleware edits only the outgoing
request copy. It keeps leading system messages, injected memory and language
preferences, the latest durable context, and the current user turn. Quotes and
sidecar context stay with the current question and can be trimmed with older
turns. A hidden Save Agent command starts a new turn. The guard shortens older
tool output first, then drops old messages in order, keeping each tool call
with its results. Checkpoints, saved messages, and the UI keep the original
history, so the next request starts from the same state.

If a provider still rejects a request with a context-overflow error, the LLM
error middleware recognizes the status and error code and retries once with the
same request-only trim. It reserves space for output and uses the provider's
reported prompt count, when available, to convert the remaining budget into
local token estimates. If the provider omits the limit or the calculated budget
would still fit the rejected request, the retry targets 60% of the original
estimated token count. If the current turn alone exceeds the budget, the
middleware reports the error without sending an unchanged request. The
proactive guard also does nothing when the model entry has no
`context_window`; in that deployment, the provider-specific recovery path is the
only bound.

If the errors persist:

1. Lower trigger thresholds to summarize earlier
2. Reduce `keep` value to preserve fewer messages
3. Check if individual messages are very large
4. Consider using fraction-based triggers
5. Declare `context_window` on the model entry so the request guard can size the budget

## Implementation Details

### Code Structure

- **Configuration**: `packages/harness/deerflow/config/summarization_config.py`
- **Integration**: `packages/harness/deerflow/agents/lead_agent/agent.py`
- **Middleware**: Uses `langchain.agents.middleware.SummarizationMiddleware`

### Middleware Order

Durable context capture runs before summarization so task delegations and
loaded skill references are recorded before their raw tool messages can be
compacted. It records in-progress dispatches as well as terminal result
summaries. Summarization then reduces message history before downstream
middlewares such as title generation, memory queuing, and clarification:

1. Runtime middlewares, including ThreadData and Sandbox initialization
2. DynamicContextMiddleware
3. SkillActivationMiddleware
4. DurableContextMiddleware
5. **SummarizationMiddleware** ← Runs here
6. Downstream lead middlewares such as Title, Memory, and Clarification

### State Management

- Summarization configuration is loaded from `config.yaml`
- Generated summaries are stored in `ThreadState.summary_text`, not as regular `messages`
- The message reducer removes compacted raw messages while the checkpointer persists `summary_text`
- DurableContextMiddleware projects `summary_text` and the active `goal` objective back into later model calls as hidden durable context data

## Example Configurations

### Minimal Configuration
```yaml
summarization:
  enabled: true
  trigger:
    type: tokens
    value: 4000
  keep:
    type: messages
    value: 20
```

### Production Configuration
```yaml
summarization:
  enabled: true
  model_name: gpt-4o-mini  # Lightweight model for cost efficiency
  trigger:
    - type: tokens
      value: 6000
    - type: messages
      value: 75
  keep:
    type: messages
    value: 25
  trim_tokens_to_summarize: 5000
```

### Multi-Model Configuration
```yaml
summarization:
  enabled: true
  model_name: gpt-4o-mini
  trigger:
    type: fraction
    value: 0.7  # 70% of model's max input
  keep:
    type: fraction
    value: 0.3  # Keep 30% of max input
  trim_tokens_to_summarize: 4000
```

### Conservative Configuration (High Quality)
```yaml
summarization:
  enabled: true
  model_name: gpt-4  # Use full model for high-quality summaries
  trigger:
    type: tokens
    value: 8000
  keep:
    type: messages
    value: 40  # Keep more context
  trim_tokens_to_summarize: null  # No trimming
```

## References

- [LangChain Summarization Middleware Documentation](https://docs.langchain.com/oss/python/langchain/middleware/built-in#summarization)
- [LangChain Source Code](https://github.com/langchain-ai/langchain)
