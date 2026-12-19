# Agent Tasks paired experiments

Use Agent Tasks to compare a single change to context, configuration, Harness
middleware or a public Skill. The Gateway runs both arms on the same tasks.
Review the Markdown report and use its paired JSON results in CI.

[Agent Tasks overview and guide index · 系统总览与中英文目录](../scripts/benchmark/agent_tasks/README.md)
· [Development instructions · 开发指引](../scripts/benchmark/agent_tasks/AGENTS.md)

## First run

Run file delivery and a summary-template comparison locally with synthetic data. No provider key is needed.
[Quick start](../scripts/benchmark/agent_tasks/docs/en/quick-start.md) · [快速入门](../scripts/benchmark/agent_tasks/docs/cn/quick-start.md)

## Pick a public experiment

Compare the eight examples, their prerequisites and the expected outcome of each arm.
[Design an A/B test](../scripts/benchmark/agent_tasks/docs/en/experiments.md) · [设计 A/B 实验](../scripts/benchmark/agent_tasks/docs/cn/experiments.md)

## Compare one context switch

Create a private YAML, preview a subagent toggle and check delivery under both settings.
[Design an A/B test](../scripts/benchmark/agent_tasks/docs/en/experiments.md#run-your-first-change) · [设计 A/B 实验](../scripts/benchmark/agent_tasks/docs/cn/experiments.md#第一次改动)

## How Plan prepares the two arms

Trace the four contracts, allowed differences and runtime receipts.
[Architecture](../scripts/benchmark/agent_tasks/docs/en/arch.md) · [架构与职责](../scripts/benchmark/agent_tasks/docs/cn/arch.md)

## Compare the body of a public Skill

Hold metadata and scripts fixed and check activation against the selected Git revisions.
[Public Skills](../scripts/benchmark/agent_tasks/docs/en/skills.md) · [公共技能](../scripts/benchmark/agent_tasks/docs/cn/skills.md)

## Shared agent environment

Select file tools or a reviewed Docker profile and verify isolation and cleanup.
[Environments](../scripts/benchmark/agent_tasks/docs/en/environments.md) · [执行环境](../scripts/benchmark/agent_tasks/docs/cn/environments.md)

## Trusted local source comparisons

Stage reviewed Harness patches against one local baseline.
[Middleware patches](../scripts/benchmark/agent_tasks/docs/en/middleware.md) · [中间件源码](../scripts/benchmark/agent_tasks/docs/cn/middleware.md)

### Context budget boundary

Calibrate the request first, then check one token below, at and above the protected-message boundary.
[Middleware patches](../scripts/benchmark/agent_tasks/docs/en/middleware.md#measure-the-exact-budget-boundary) · [中间件源码](../scripts/benchmark/agent_tasks/docs/cn/middleware.md#测量恰好装下当前消息的预算边界)

### System prompt stability

Match the tool invocation to its receipt and compare the system prompt before and after a retry.
[Middleware patches](../scripts/benchmark/agent_tasks/docs/en/middleware.md#verify-prompt-stability-across-a-tool-call) · [中间件源码](../scripts/benchmark/agent_tasks/docs/cn/middleware.md#验证工具调用前后的系统提示)

## Evidence for offline checks

Declare required and optional evidence, record its scope and check completeness.
[Evidence and observers](../scripts/benchmark/agent_tasks/docs/en/evidence.md) · [证据与观察器](../scripts/benchmark/agent_tasks/docs/cn/evidence.md)

### Running a scripted experiment with the test observer

Use the offline adapter for Plan and Run, then the ordinary reader for Grade and Report.
[Evidence and observers](../scripts/benchmark/agent_tasks/docs/en/evidence.md#run-with-the-approved-fixtures) · [证据与观察器](../scripts/benchmark/agent_tasks/docs/cn/evidence.md#使用获准的测试观察器) · [Scripted models](../scripts/benchmark/agent_tasks/docs/en/scripts.md) · [脚本模型](../scripts/benchmark/agent_tasks/docs/cn/scripts.md)

### Compaction observation

Compare two summary prompts and reverse the contrast in a second experiment.
[Compaction](../scripts/benchmark/agent_tasks/docs/en/compaction.md) · [上下文压缩](../scripts/benchmark/agent_tasks/docs/cn/compaction.md)

#### Zero events and lost events

Use the journal and stored state to establish whether an empty event stream is meaningful.
[Compaction](../scripts/benchmark/agent_tasks/docs/en/compaction.md#distinguish-silence-from-a-measured-zero) · [上下文压缩](../scripts/benchmark/agent_tasks/docs/cn/compaction.md#区分没有收到事件与实测为零)

#### Limits

Review the scope of scripted comparisons and the measurements that require a separate live study.
[Release checks](../scripts/benchmark/agent_tasks/docs/en/acceptance.md) · [版本验收](../scripts/benchmark/agent_tasks/docs/cn/acceptance.md) · [Troubleshooting and privacy](../scripts/benchmark/agent_tasks/docs/en/operations.md) · [排错与隐私](../scripts/benchmark/agent_tasks/docs/cn/operations.md)

## Read a result and use it in CI

Check eligible pairs, cost coverage and failed checks before applying a policy to the current report ID.
[Read a report](../scripts/benchmark/agent_tasks/docs/en/reports.md) · [解读报告](../scripts/benchmark/agent_tasks/docs/cn/reports.md) · [Grading rules](../scripts/benchmark/agent_tasks/docs/en/grading.md) · [判分规则](../scripts/benchmark/agent_tasks/docs/cn/grading.md) · [CI integration](../scripts/benchmark/agent_tasks/docs/en/ci.md) · [CI 接入](../scripts/benchmark/agent_tasks/docs/cn/ci.md)

## Versioned execution batches

Freeze a design, execute it once and retain versioned grades and reports.
[Archives and regrading](../scripts/benchmark/agent_tasks/docs/en/archive.md) · [归档与重评](../scripts/benchmark/agent_tasks/docs/cn/archive.md) · [CLI reference](../scripts/benchmark/agent_tasks/docs/en/cli.md) · [命令行参考](../scripts/benchmark/agent_tasks/docs/cn/cli.md) · [Python API](../scripts/benchmark/agent_tasks/docs/en/python.md) · [Python 接口](../scripts/benchmark/agent_tasks/docs/cn/python.md)

### Regrade without another execution

Change a reviewed rubric in a private copy and verify that the original execution and evidence digest stay fixed.
[Archives and regrading](../scripts/benchmark/agent_tasks/docs/en/archive.md#regrade-without-running-the-agent-again) · [归档与重评](../scripts/benchmark/agent_tasks/docs/cn/archive.md#复用同一批证据重评)

## Per-turn uploads and snapshots

Build a task, validate examples and verify when inputs, drafts and final deliverables become visible.
[Task authoring](../scripts/benchmark/agent_tasks/docs/en/tasks.md#deliver-inputs-over-several-turns) · [编写任务](../scripts/benchmark/agent_tasks/docs/cn/tasks.md#分轮提供材料) · [Regression matrix](../scripts/benchmark/agent_tasks/docs/en/regression.md) · [回归矩阵](../scripts/benchmark/agent_tasks/docs/cn/regression.md)
