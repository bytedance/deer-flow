# 快速入门

[总览与目录](../../README.md) · [English](../en/quick-start.md)

先验证一次文件交付，再观察一项两组都通过、实际行为却有差异的上下文改动。请使用可信的仓库检出，准备 Git、Python 3.12、uv 和 POSIX Shell。系统为每次试验启动本地 Gateway。两个例子使用合成数据和脚本模型，无需启动前端、Docker 或 PostgreSQL，也无需模型密钥。

## 准备后端

在仓库根目录运行。首次安装可能需要访问软件包仓库。后续步骤在同一个 Shell 的 `backend/` 目录中执行。

```sh
cd backend
uv sync --locked --group dev
```

## 验证一次文件交付

在仓库外创建私有归档。命令依次自检任务、冻结计划、运行两组、评分和生成报告。

```sh
ARCHIVE=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline smoke --batch smoke --archive "$ARCHIVE"
printf '%s\n' "$ARCHIVE/index.md"
```

打开打印出的索引，进入 [smoke](../../experiments/smoke.yaml) 报告。应有 **1/1 个有效配对**，两组均通过且这一对用量完整。打开评分明细，查看 `delivered`、`parses` 和 `totals`。脚本交付的 `outputs/summary.json` 中总额应为 1,400。

这里改变了延迟加载工具的策略。当前没有可延迟加载的 MCP 工具，所以本例只验证流程和文件交付。

## 两组都通过时如何发现差异

在同一归档中追加一个设计。本次使用的测试入口只在当前调用中启用经过审查的观察器，且只接受脚本执行。

```sh
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline compaction-observation --batch smoke --archive "$ARCHIVE"
printf '%s\n' "$ARCHIVE/index.md"
```

打开新生成的[压缩报告](compaction.md)。应有 **2/2 个有效配对**，两对用量完整，通过率差值为零。再看逐次试验的检查结果。

| 任务 | 对照组 A | 候选组 B |
| --- | --- | --- |
| `compaction-single` | 第 3 轮压缩一次，指令标题计数为 0 | 第 3 轮压缩一次，指令标题计数为 1 |
| `compaction-none` | `no_events_confirmed` | `no_events_confirmed` |

标题计数能证明到达摘要模型的指令有差异。两组收到同一份脚本摘要。缺少观测时，这个问题就无法回答。

## 保留哪些结果

评审时打开 `reports/<id>/report.md`，自动化读取同目录的 `report.json`。归档包含索引、提示、日志和判分明细，请私下保存。即使命令正常结束，有效配对仍可能为零。用退出码决定是否放行前，请先阅读 [CI 接入](ci.md)。

第二条实验命令若提示 `no_provider`，请核对测试入口和 `PYTHONPATH=.:tests`。再次实验可换一个新归档，也可向完整的现有归档追加新设计。每个设计只执行一次。

## 换成自己的改动

只改设置时从[单个 YAML](experiments.md)开始。要增加任务或修改响应脚本时，按[独立实验目录教程](tasks.md)操作。两种方式都无需编辑内置的五个任务。

---

[设计 A/B 实验](experiments.md) · [解读报告](reports.md) · [排错与隐私](operations.md)
