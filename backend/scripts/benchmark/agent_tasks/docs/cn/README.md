# Agent Tasks

用同一组任务验证 DeerFlow 的上下文、配置、Harness 中间件或公共 Skill
的一项改动。任务分别通过本地 Gateway 运行在对照组 A 和候选组 B。Markdown
报告展示结果并链接到证据，CI 使用同一结果的 JSON。重新评分时可以更换判据，
无需再次调用模型。

[English README](../../README.md) / [English guide index](../en/README.md)

示例使用合成输入和脚本响应，通过真实 Gateway 运行，无需模型密钥。它们验证固定
脚本下的行为。真实模型质量和费用需要单独测量。

**v0.1 包含三个实验和五个任务。** 请先阅读[实验清单](../en/experiments.md)。
新场景应随改动放在[独立实验目录](../en/tasks.md)中。专用 CI 冒烟任务只运行两组
冒烟比较。

## 工作流程

| 阶段 | 职责 | 交付物 |
| --- | --- | --- |
| Plan | 冻结改动、输入、证据和试验顺序 | 两组差异与冻结计划 |
| Run | 隔离执行每次试验并封存记录 | 每次试验的执行证据 |
| Grade | 核验证据并对两组使用相同检查 | 逐项判定与不可评分原因 |
| Report | 按任务和重复序号配对，再比较有效配对 | 配对分母、差值、用量和证据链接 |

任务定义一个场景。一次试验是在一组上的一次尝试。同一任务和重复序号的两组
试验组成一对。缺少一次试验可能导致整对无法比较。解释差值前必须先看分母。

## 使用与开发目录

| 文档 | 适用场景 |
| --- | --- |
| [快速入门](quick-start.md) | 跑通两组离线比较 |
| [设计 A/B 实验](experiments.md) | 选择场景或修改设置 |
| [中间件源码](middleware.md) | 重放源码改动并比较提示 |
| [上下文压缩](compaction.md) | 测试摘要模板及其阴性对照 |
| [公共技能](skills.md) | 比较两个版本或固定 Skill catalog |
| [编写任务](tasks.md) | 编写夹具和判据，包括逐轮上传 |
| [脚本模型](scripts.md) | 编排工具调用、重试和摘要 |
| [执行环境](environments.md) | 选择文件工具或隔离 Docker |
| [解读报告](reports.md) | 核对配对、用量覆盖和差值 |
| [判分规则](grading.md) | 区分任务失败和证据缺失 |
| [归档与重评](archive.md) | 执行冻结计划并比较评分版本 |
| [CI 接入](ci.md) | 核验确切结果并决定是否放行 |
| [命令行参考](cli.md) | 了解各命令读写内容和返回值 |
| [Python 接口](python.md) | 从代码驱动相同阶段 |
| [排错与隐私](operations.md) | 排查漂移、模型和隔离问题 |
| [架构与职责](arch.md) | 理解数据流和扩展点 |
| [证据与观察器](evidence.md) | 声明观测需求并核对覆盖 |
| [回归矩阵](regression.md) | 按行为查找测试 |
| [版本验收](acceptance.md) | 验证支持的 v0.1 范围 |

## 模块目录

| 模块 | 职责 |
| --- | --- |
| [experiments/](../../experiments/) · [tasks/](../../tasks/) | 实验比较与可复用场景 |
| [scripted/](../../scripted/) · [environments/](../../environments/) | 模型响应与执行配置 |
| [cli/](../../cli/) | 命令、进度与输出 |
| [core/](../../core/) | 计划、证据契约、评分、配对和归档 |
| [runtime/](../../runtime/) | Worker、Gateway、观测与清理 |
| [测试适配器](../../../../../tests/support/agent_tasks_offline.py) / [CI 策略](../../../../../tests/support/agent_tasks_ci.py) | 离线观察器和仓库检查 |

修改实现前请先阅读[AGENTS.md](../../AGENTS.md)。
