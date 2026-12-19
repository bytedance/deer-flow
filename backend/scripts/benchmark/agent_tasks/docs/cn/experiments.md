# 设计 A/B 实验

[总览与目录](../../README.md) · [English](../en/experiments.md)

先提一个可能被实验推翻的问题。例如，打开子 Agent 后，主 Agent 的可用工具会变化吗？原来的 CSV 交付还能完成吗？如果要判断委派是否成功，还需要一道强制产生子调用、核对调用与返回结果的任务。

## 选择起点

点击实验名查看 YAML，点击第二列查看运行步骤。原生证据用普通入口，模型请求与压缩观测用测试入口。所有样例均使用脚本模型。最后一列为各组**通过次数**，顺序为对照组 A / 候选组 B，分母是第三列的有效配对数。

| 实验 | 入口与条件 | 配对数 | A / B |
| --- | --- | ---: | ---: |
| [`smoke`](../../experiments/smoke.yaml) | [普通](quick-start.md) | 1 | 1 / 1 |
| [`compaction-observation`](../../experiments/compaction-observation.yaml) | [观察器](compaction.md) | 2 | 2 / 2 |
| [`context-budget-calibration`](../../experiments/context-budget-calibration.yaml) | [观察器，干净的 Harness](middleware.md) | 1 | 1 / 1 |
| [`context-budget-boundary`](../../experiments/context-budget-boundary.yaml) | [观察器，先核对校准](middleware.md) | 3 | 2 / 3 |
| [`system-prompt-stability`](../../experiments/system-prompt-stability.yaml) | [观察器，干净的 Harness](middleware.md) | 2 | 0 / 2 |
| [`data-dictionary-guidance`](../../experiments/data-dictionary-guidance.yaml) | [普通，两个 Skill 提交](skills.md) | 2 | 2 / 2 |
| [`data-dictionary-sql`](../../experiments/data-dictionary-sql.yaml) | [普通，两个提交和 Docker 镜像](environments.md) | 2 | 2 / 2 |
| [`data-dictionary-sql-small`](../../experiments/data-dictionary-sql-small.yaml) | [同上，较小资源规格](environments.md) | 2 | 2 / 2 |

预算和系统提示样例有意在 A 组恢复旧行为。预期的失败说明任务能分辨两个版本。即使通过总数相同，失败项变化也要核查。

## 第一次改动

完成[环境准备](quick-start.md)，留在 `backend/`。下例创建私有 YAML，保留原有实验定义。执行最后一行前先查看预览。

```sh
CASE=$(mktemp -d)
cat > "$CASE/context-toggle.yaml" <<'YAML'
name: context-toggle
declared_lever: context.subagent_enabled
model:
  name: scripted
  display_name: Scripted
  use: scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel
  model: scripted
trials: 1
tasks: [deliver-csv-summary]
arms:
  control: {context: {subagent_enabled: false}}
  treatment: {context: {subagent_enabled: true}}
YAML
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks plan "$CASE/context-toggle.yaml"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline "$CASE/context-toggle.yaml" --batch pilot --archive "$CASE/archive"
```

预览应显示 `false` 和 `true`、不同的装配指纹，以及 `SubagentLimitMiddleware` 和任务工具等变化。打开 `$CASE/archive/index.md`。两组应交付同一份正确文件，形成一个有效配对。操作顺序由脚本指定。

## 只改变一个变量

| 想改什么 | 写在哪里 | 如何确认 |
| --- | --- | --- |
| 配置项 | `arms.<arm>.config` 中的嵌套键，如 [smoke](../../experiments/smoke.yaml) 的 `tool_search.enabled` | 变量路径省略 `config.` 前缀。核对解析后的值和装配差异 |
| 每次执行的上下文 | `arms.<arm>.context`，用上例的 `context.` 路径 | 查看生效策略、中间件和可用工具 |
| Harness 逻辑 | [在同一基线上为两组指定补丁](middleware.md) | 核对实际改动模块、加载回执和目标行为 |
| 公共技能 | [同一正文的两份本地提交](skills.md) | 确认文件范围和实际激活 |

配置要按层级写成映射。键名里直接写点号只表示一个键。两组可共用固定覆盖值。改变声明路径之外的字段、同时改变配置和上下文，都会被拒绝。不同环境变量若解析到相同值，无法形成对照。重试等待时间等设置即使取值不同，装配相同也无法通过配置对照校验。

Plan 先合并任务设置，再应用各组覆盖。任务可能固定自己的模型，请逐题核查实际模型、行为与 `descriptor_diff`。[执行器负责的设置](../../core/config.py)包括存储、日志、运行环境、记忆、标题生成、工具审批和扩展等。使用允许的文件工具及经过审查的模型实现。凭据规则见[隔离与隐私](operations.md)。

## 运行前约定比较方法

1. 写下预期变化、触发它的场景和应保持不变的相邻场景。两组使用同一套判据。
2. 选择共同环境和预算。实验级 `budget` 会替换任务预算。`trials` 为**每题每组的重复次数**。两题各重复两次，共四对、八次试验。
3. 固定必需证据。场景前提不成立时排除整对，行为确实失败时保留成绩。在看到结果前约定 CI 允许的失败项和最低覆盖。
4. 每次重复都按题目顺序执行。奇数次 A 先跑，偶数次 B 先跑。只跑一轮时总是 A 先跑。`smoke`、`pilot` 和 `formal` 只标识批次用途，不改变模型、顺序和样本量。

需要执行已经审阅的那份计划时，请用[冻结计划](archive.md)。普通预览和 `pipeline` 会各自生成新计划。

---

[编写任务](tasks.md) · [中间件源码](middleware.md) · [上下文压缩](compaction.md) · [CI 接入](ci.md)
