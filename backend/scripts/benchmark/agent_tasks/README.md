# Agent Tasks

Compare **one change** to DeerFlow's context, configuration, Harness middleware
or a public Skill. Run the same tasks through the local Gateway on control (A)
and treatment (B). A Markdown report shows the outcomes and links to their
evidence. CI reads the same results as JSON. Regrade a run to test a new rubric
without calling the model again.

**用同一组任务验证一个改动。** 先确认两组实际加载了什么，再看目标行为是否发生、任务是否完成、代价如何。报告单列未能比较的样本和原因。改判据时可以复用已有证据。

**[Quick start](docs/en/quick-start.md) · [快速入门](docs/cn/quick-start.md)**

The examples use synthetic inputs and scripted responses. They exercise the
real Gateway and require no model credentials. They test behavior under a
fixed script. Live model quality and billing need separate measurements.

示例通过真实 Gateway 运行合成任务和固定脚本，无需模型密钥。真实模型的质量和费用需要单独测量。

**v0.1 includes three experiments and five tasks.** Start with [the catalog](docs/en/experiments.md).
Bring a new scenario in a [standalone directory](docs/en/tasks.md) alongside your change.
Only the two smoke comparisons run in the dedicated CI smoke job.

**v0.1 内置三个实验、五个任务。** 先查[实验清单](docs/cn/experiments.md)，新场景随改动放进[独立实验目录](docs/cn/tasks.md)。CI 的冒烟作业只跑前两个实验。

## How it works · 工作流程

| Stage | Responsibility | 交付物 |
| --- | --- | --- |
| Plan | Freeze the change, inputs, evidence and trial order | 两组差异与计划 |
| Run | Execute each trial in isolation and seal its records | 每次试验的执行证据 |
| Grade | Verify the evidence and apply the same checks to both arms | 逐项判定与不可评分原因 |
| Report | Match task and repetition, then compare eligible pairs | 配对分母、差值、用量和证据链接 |

A task defines one scenario. A trial is one attempt on one arm. A pair needs
both arms for the same task and repetition. A missing trial can remove a pair.
Always read the denominator before the delta.

一道任务可以重复多次。同一任务、同一重复序号的两组试验组成一对。先看有多少对纳入了比较，再解释差值。

## Guides · 使用与开发目录

| English | 简体中文 | Use case · 适用场景 |
| --- | --- | --- |
| [Quick start](docs/en/quick-start.md) | [快速入门](docs/cn/quick-start.md) | Run two offline comparisons · 跑通两组离线实验 |
| [Design an A/B test](docs/en/experiments.md) | [设计 A/B 实验](docs/cn/experiments.md) | Choose a case or change a setting · 选题、改配置或上下文 |
| [Middleware patches](docs/en/middleware.md) | [中间件源码](docs/cn/middleware.md) | Replay a change and compare prompts · 复现源码差异、验证提示稳定性 |
| [Compaction](docs/en/compaction.md) | [上下文压缩](docs/cn/compaction.md) | Test a new summary template and its negative control · 更换摘要模板、核对阴性对照 |
| [Public Skills](docs/en/skills.md) | [公共技能](docs/cn/skills.md) | Compare two revisions of one Skill · 比较同一技能的两个正文版本 |
| [Task authoring](docs/en/tasks.md) | [编写任务](docs/cn/tasks.md) | Build fixtures and checks, including turn uploads · 设计输入、逐轮上传和判据 |
| [Scripted models](docs/en/scripts.md) | [脚本模型](docs/cn/scripts.md) | Prescribe calls, retries and summaries · 编排工具调用、重试和摘要 |
| [Environments](docs/en/environments.md) | [执行环境](docs/cn/environments.md) | Select file tools or isolated Docker · 选择文件工具或隔离容器 |
| [Read a report](docs/en/reports.md) | [解读报告](docs/cn/reports.md) | Check pairs, cost coverage and deltas · 核对分母、用量覆盖和差值 |
| [Grading rules](docs/en/grading.md) | [判分规则](docs/cn/grading.md) | Distinguish a failure from missing evidence · 区分任务失败和证据缺失 |
| [Archives and regrading](docs/en/archive.md) | [归档与重评](docs/cn/archive.md) | Run a frozen plan and compare grade versions · 执行冻结计划、比较不同评分版本 |
| [CI integration](docs/en/ci.md) | [CI 接入](docs/cn/ci.md) | Verify the exact result and decide whether to pass · 核验本次结果并执行放行规则 |
| [CLI reference](docs/en/cli.md) | [命令行参考](docs/cn/cli.md) | Know what each command reads, writes and returns · 查输入、输出与退出码 |
| [Python API](docs/en/python.md) | [Python 接口](docs/cn/python.md) | Drive the same stages from code · 在 Python 中调用各阶段 |
| [Troubleshooting and privacy](docs/en/operations.md) | [排错与隐私](docs/cn/operations.md) | Diagnose drift, provider and isolation issues · 排查漂移、模型和隔离问题 |
| [Architecture](docs/en/arch.md) | [架构与职责](docs/cn/arch.md) | Understand the data flow and extension points · 理解数据流、职责和扩展点 |
| [Evidence and observers](docs/en/evidence.md) | [证据与观察器](docs/cn/evidence.md) | Require observations and verify coverage · 声明观测需求并校验覆盖 |
| [Regression matrix](docs/en/regression.md) | [回归矩阵](docs/cn/regression.md) | Find the test for a behavior · 按行为查找回归用例 |
| [Release checks](docs/en/acceptance.md) | [版本验收](docs/cn/acceptance.md) | Verify the supported v0.1 scope · 逐项验收首版能力 |

## Source map · 模块目录

| Module | Owns · 职责 |
| --- | --- |
| [experiments/](experiments/) · [tasks/](tasks/) | Comparisons and reusable scenarios · 实验定义与任务判据 |
| [scripted/](scripted/) · [environments/](environments/) | Model responses and execution profiles · 响应脚本与运行条件 |
| [cli/](cli/) | Commands, progress and display · 命令、进度与输出 |
| [core/](core/) | Planning, evidence contracts, grading, pairing and archives · 契约与离线评估 |
| [runtime/](runtime/) | Workers, Gateway, observations and cleanup · 试验执行与取证 |
| [Test adapters](../../../tests/support/agent_tasks_offline.py) · [CI policy](../../../tests/support/agent_tasks_ci.py) | Approved offline observers and repository checks · 测试观察器与放行策略 |

For implementation changes start with [AGENTS.md](AGENTS.md).
修改代码前请先阅读模块开发指引。
