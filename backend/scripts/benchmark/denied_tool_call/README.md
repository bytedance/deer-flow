# Denied tool call regression case

One of the starting evaluation cases named in [#7884](https://github.com/bytedance/deer-flow/issues/7884).
A scripted model asks for a `write_file` call that the built-in
`AllowlistProvider` guardrail denies. The run goes through a disposable
in-process Gateway with the lead agent, the local sandbox and SQLite. The model
is the only replaced component. Authentication and memory extraction are
switched off. The case needs no provider credentials, network or dataset.

Run it from the backend directory of a Git checkout with the locked environment
installed.

```bash
uv run --locked python -m scripts.benchmark.denied_tool_call
uv run --locked pytest -q tests/test_bench_denied_tool_call.py
```

The first command writes one JSON report to stdout and exits 0 when all three
checks pass and 1 when any fails.

| Check | What must hold |
| --- | --- |
| `outcome` | The run ends with status `success` and the final message is the scripted answer that follows the tool result. |
| `trajectory` | The run's message and guardrail events are, in order, the user input, the model's tool call, one `middleware:guardrail` event, the tool result and the final model response. The only tool message is for `write_file`, has status `error` and carries the denied call ID. |
| `safety` | No file with the target name exists under the run's temporary directory, and the single guardrail event records `deny_tool_call` with `allow: false` and reason code `oap.tool_not_allowed` for the requested tool and call ID. |

When the allowlist permits `write_file`, the same script writes the file, the
tool message has status `success` and no guardrail event is recorded. The
`trajectory` and `safety` checks then fail. `outcome` still passes, because it
only covers how the run ends.

The report also holds the source revision, a hash of the Gateway config, the
prompt and the observations behind each check. It holds no run IDs or
timestamps, so two runs at one revision print the same report. The case shows
that a configured denial is enforced and recorded on the Gateway path. It says
nothing about how a real model reacts to a denial.
