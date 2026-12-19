# Agent Tasks

Agent Tasks compares one change on two arms through the local Gateway. Start
with the [guide index](README.md) and [architecture](docs/en/arch.md) for the
boundary between the experiment, recorded evidence and CI policy.

## Design an experiment

1. Write a falsifiable prediction and a neighboring case that should stay
   unchanged. Reuse an existing task and intervention when they can express
   the question. Hold inputs, budget, environment and checks fixed across arms.
2. Choose evidence for the actual trigger and the resulting behavior. Verify
   each arm against its own preview. An import or a changed assembly alone
   cannot prove that the intended path ran.
3. Use positive and negative examples to validate each check. Mark a missed
   scenario as a precondition failure so it cannot count against an arm.
   Keep actual behavioral failures in the denominator.
4. Decide the expected coverage, direction and exclusions before running.
   Read both grades of every discordant pair. Apply the [CI policy](docs/en/ci.md)
   to the report from this invocation. Keep raw evidence private.

## Follow the owning module

| Area | Development boundary |
| --- | --- |
| [experiments](experiments/AGENTS.md) | Specify the one change, common conditions and task selection. |
| [tasks](tasks/AGENTS.md) | Define inputs, trigger conditions, fixtures and arm-independent checks. |
| [scripted](scripted/AGENTS.md) | Supply repeatable model responses and failure scenarios. |
| [environments](environments/AGENTS.md) | Declare reviewed profiles and runtime capabilities. |
| [core](core/AGENTS.md) | Plan, schedule, verify, grade, pair and version the results. |
| [runtime](runtime/AGENTS.md) | Start isolated workers, drive Gateway, collect evidence and reclaim resources. |
| [cli](cli/AGENTS.md) | Route commands and render progress and results. |
| [docs](docs/AGENTS.md) | Keep bilingual guides, runnable examples and the index aligned. |

Keep specialized scenarios in a [standalone directory](docs/en/tasks.md)
alongside the change that needs them. Reserve the built-in catalog for
reusable, distinct mechanisms that the core comparisons demonstrate.
Prefer data and a task probe for a new case. Extend the evidence contract
only when existing artifacts, events and state cannot answer the question.
Keep compatibility imports at this level because frozen probes and model
definitions resolve them by name. Files inside the code packages participate
in the [runner identity](docs/en/operations.md), including scoped guides.

## Verify

From the repository root, run the focused checks in the owning guide and
the following offline suite. Use the [release checklist](docs/en/acceptance.md)
for integration and the optional environment tests.

```sh
make check-agent-guidance
cd backend
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks validate-tasks
make test-benchmark
```
