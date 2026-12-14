# Long-horizon stop diagnostics

Run the synthetic comparison from `backend/` with the locked environment installed.

```bash
uv run --locked python -m scripts.benchmark.long_horizon_stop
uv run --locked pytest -q tests/test_loop_detection_result_progress.py
```

The command writes JSON to stdout. Redirect stdout to save a report. The
fixture uses a scripted chat model, a local tool, LangGraph and DeerFlow's
`LoopDetectionMiddleware`. Each run starts with a fresh graph and guard.
The script needs no provider credentials or dataset.

Every case requests the same tool with the same arguments for up to twelve
rounds. In the advancing case, each observation reports one more completed
step. In the stalled case the tool keeps reporting step 1. The script repeats
both cases at two graph step limits. A graph step can execute middleware,
a model or tools, so the limit counts more than tool executions.

| Job state | Step limit | Observed stop reason | Tool executions | Last progress call |
| --- | ---: | --- | ---: | ---: |
| Advancing | 32 | recursion_capped | 10 | 10 |
| Advancing | 100 | completed | 12 | 12 |
| Stalled | 32 | loop_capped | 4 | 1 |
| Stalled | 100 | loop_capped | 4 | 1 |

These counts were measured with LangGraph 1.2.14 and LangChain 1.3.14.
The tool records actual executions. The guard strips the fifth stalled
request before it reaches the tool. `last_progress_call` is the one-based
index of the last increase in completed steps, or null before any progress.
Completion requires all twelve ordered observations and the scripted final
answer. A normal return missing that evidence is reported as `incomplete`.

The comparison isolates the effect of graph budget and repeated results in
this small graph. Other middleware stacks can spend different numbers of
steps per round. The job counter is specific to this fixture. The report
also includes the fixture version, prompt, guard settings, package versions
and source revision when Git can resolve it.
