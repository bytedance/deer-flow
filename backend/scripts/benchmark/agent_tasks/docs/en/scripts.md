# Scripted models

[All guides](../../README.md) · [简体中文](../cn/scripts.md)

Use a fixed response when the question concerns what the Gateway sends to the model, how a tool handles a call, or how a retry changes the recorded state. The script supplies responses. The Gateway, middleware, tools, streaming and persistence run normally.

## Bind a script to a task

Save one `scripted/<task-id>.yaml` per scripted task, next to the `tasks/` folder in a [standalone directory](tasks.md). Both arms share the file. A standalone YAML definition uses the installed [scripts](../../scripted/). See the [delivery script](../../scripted/deliver-csv-summary.yaml) and the [CSV task](../../tasks/deliver-csv-summary/task.yaml). Set this model in the experiment.

```yaml
model:
  name: scripted
  display_name: Scripted
  use: scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel
  model: scripted
```

Each entry of `turns` is a nonempty list of model steps for one user turn. A step can return text, named tool calls with argument mappings, or both. Give the model a follow-up step after the tool results. End the turn with a final answer. Match the number of task turns. Plan reads the files up front. A model call beyond the script, an unreadable script or an unsupported caller is a fixture fault that needs investigation.

## Exercise a retry

The [tool result scenario](../../scripted/system-stable-tool-result.yaml) starts with `seed/uploads/note.txt`. Read it, then return an HTTP 429 once while answering. The host can retry the same request and receive `lantern`.

```yaml
position: ledger
turns:
  - - tool_calls: [{name: read_file, args: {description: Read the note, path: /mnt/user-data/uploads/note.txt}}]
    - {raise: {status: 429, times: 1}, text: lantern}
```

| Step | Effect |
| --- | --- |
| `raise: {status: 503}` | Repeat a provider status error on every attempt. Optional `code` and `message` mimic SDK metadata |
| `raise: {error: timeout}` or `{error: connection}` | Simulate a transport error |
| `raise: {status: 429, times: 1}` with a response | Fail the first attempt and answer on the next one. Put a positive `times` **inside** the mapping |
| `raise: synthetic fault` | Raise an unrecognized error. Useful for testing error handling, distinct from a known provider failure |
| `block: true` | Wait for cancellation. Set a short wall budget for this test |

A recovered call and a final provider failure have different [grading rules](grading.md). Inspect the attempt sequence and the final state. A scripted failure does not force the host to retry.

## Keep the right step after history changes

- With `position: history`, the model reads the latest `scripted:<turn>:<step>` response ID in the conversation. The positions start at zero. The system prompt and tool list do not choose a response.
- With `position: ledger`, position survives trimming or compaction. The last answered input is the anchor. Repeating it plays that step again. A different input advances. An exception does not advance. Inputs include roles, contents, tool calls and tool result associations, ignoring message IDs. Two genuinely distinct consecutive requests with identical inputs are indistinguishable here.
- Inspect `script-progress.jsonl` in the trial to explain a retry or a skipped step. Compare the recorded input and attempt sequence with the tool events. Choose the ledger for [budget boundaries](middleware.md) or compaction.

## Answer the summarizer separately

Add a top-level section alongside `turns` for a test of the summarization middleware.

```yaml
summary:
  text: A synthetic summary of the prior turns.
  markers: {heading: "## ACTIVE USER REQUIREMENTS"}
```

A summary call returns this fixed text without consuming a lead step. The response metadata records counts in the instruction prefix. A missing prefix boundary gives an unknown count. A measured zero means the boundary was found and the marker was absent. See [compaction](compaction.md) for an example that changes the prefix.

The [model implementation](../../runtime/scripted_model.py) estimates usage from input, bound tool schemas and output at four characters per token. Use it to diagnose size changes. Scripted answers give no estimate of provider prices, natural tool choice, summary quality or subagent behavior.

From `backend/`, exercise the failure forms and position logic with the following tests.

```sh
uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'scripted_model or scripted_ledger'
```

---

[Task authoring](tasks.md) · [Middleware patches](middleware.md) · [Compaction](compaction.md) · [Grading rules](grading.md)
