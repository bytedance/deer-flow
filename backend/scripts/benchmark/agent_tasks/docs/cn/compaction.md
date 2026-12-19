# 上下文压缩

[总览与目录](../../README.md) · [English](../en/compaction.md)

更换摘要提示后，两组可能仍然全部通过。要确认新指令真的送达摘要模型，需要同时核对提示模板、压缩事件和最终会话状态。

## 复现内置对照

[准备环境](quick-start.md)后在 `backend/` 运行。

```sh
ARCHIVE=$(mktemp -d)
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline compaction-observation --batch smoke --archive "$ARCHIVE"
```

[内置实验](../../experiments/compaction-observation.yaml)对比 LangChain 1.3.14 的旧模板和 [#8114](https://github.com/bytedance/deer-flow/pull/8114) 引入的内置模板。A 组显式提供旧文本，B 组用 `null` 选择内置模板。核对两组装配的 `summary_prompt_hash`。回归测试会把两个模板的摘要与安装的包进行比较。

测试入口只为本次调用注册现有的观察器。普通 CLI 会以 `context_compaction.v1: no_provider` 拒绝创建该计划。执行完成后，普通 CLI 就可以使用封存证据重评和出报告。

| 任务 | 两组共同设置 | 两组预期 |
| --- | --- | --- |
| [compaction-single](../../tasks/compaction-single/task.yaml) | 三轮对话，阈值 5 条消息 | 第 3 轮压缩一次 |
| [compaction-none](../../tasks/compaction-none/task.yaml) | 相同对话，阈值 100 | 有独立证据确认事件数为零 |

应有 **2 对有效结果**，两组均通过两题。在 `trial_checks` 查看单次压缩的 `facts["summary-request.template_markers.active_user_requirements"]`。A 组为 **0**，B 组为 **1**。任务检查回执是否有效，无需知道分组。[CI](ci.md) 另行验证差异方向。两组收到[同一份合成摘要](../../scripted/compaction-single.yaml)。该实验能验证模板送达和状态持久化，真实摘要质量仍需单独测量。

### 追溯一次事件

1. 根据宿主记录的 Run、轮次、会话和任务标识定位事件。`context_compaction.v1` 记录的是内容摘要和计数。只凭内容摘要相同无法确定事件归属。
2. 按顺序将四个来源摘要与前两轮消息逐一比对。确认调用方是主 Agent，发生在第三轮，保留消息数为二。
3. 将输出摘要与脚本返回值、状态中的 `summary_text` 核对。当前请求应只出现一次，已压缩的四条消息应从持久状态的消息列表消失。
4. 核对同一次 Run 只有一次摘要调用，并且日志回执指向相同输出。有差异时查看[检查实现](../../tasks/compaction-single/probe.py)。

## 换用自定义模板并反转对照

让 A 组使用内置模板，B 组使用更短的模板。重复两次，覆盖两种先后顺序。保留两道任务，使用新归档。

```sh
CASE=$(mktemp -d)
cat > "$CASE/reverse.yaml" <<'YAML'
name: reverse-template
declared_lever: summarization.summary_prompt
model:
  name: scripted
  display_name: Scripted
  use: scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel
  model: scripted
trials: 2
tasks: [compaction-single, compaction-none]
arms:
  control:
    config:
      summarization:
        summary_prompt: null
  treatment:
    config:
      summarization:
        summary_prompt: "Summarize the following conversation: {messages}"
YAML
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline "$CASE/reverse.yaml" --batch pilot --archive "$CASE/archive"
```

应有 **4 对有效结果**。每次 `compaction-single` 的标记计数都是 A 组 **1**、B 组 **0**。两对 `compaction-none` 都必须确认事件数为零。仓库里的冒烟检查固定了原实验的方向和样本量，需要为这个新 YAML 单独设置预期。

第一轮用户消息引用了 `## ACTIVE USER REQUIREMENTS`。直接搜索完整请求会把引文也算进去。脚本摘要模型只统计指令前缀，遇到第一个后接换行的 `<messages>`、`<existing_summary>` 或 `<new_messages>` 开始标签就停止。直接插入 `{messages}` 时，中间件会提供后两类边界。把这些标签留给历史消息，要测的标记放在它们前面。

实测为零说明找到了前缀。计数缺失、格式错误、无法定位边界或压缩次数不符合题设，都会导致本次试验无法评分，整对从两组通过率中排除。

## 区分没有收到事件与实测为零

回调异步执行。Gateway 正常退出也不能单独证明回调已送达。采集器要求观察器在实际提供服务的应用中只注册一次，等到 Gateway 退出后再关闭，并核对日志中的 `summary_result` 和状态中的 `summary_text`。来源摘要必须依次对应压缩前已记录的消息或本次 Run 的请求。一条日志消息只能认领一次，仍留在状态中的消息不能算作已删除。

| 场景 | 清单或报告 | 如何处理 |
| --- | --- | --- |
| 未选择 | 清单无条目，原因在计划中 | 未要求观测 |
| 已确认有事件 | `complete`，`expected` 等于记录数 | 正常判分 |
| 已确认零事件 | `complete`、`expected: 0`、`no_events_confirmed` | 阴性对照可判分，模型仍有调用 |
| 缺失 | `missing`、`unobserved` | 查看原因 |
| 不完整 | `partial`、`partial_evidence` | 不把已收到的条数当作实际总数 |
| 校验失败 | `unverified` | 检查封存摘要、标识和范围 |

Grade 根据封存的 `events.jsonl` 和 `state.json` 重新推导事件数、所属 Run、每次压缩数量、来源摘要和最后一次输出，按计划校验调用方。查看 `basis`、`expected` 和可能存在的 `reason`。记录格式错误、消息列表缺失或范围不符会使相应试验失效。其他有效配对仍能生成报告。

## 观测能力的边界

- 在 `gateway.log` 查找等待回调超时的记录，在 Worker 日志查找关闭后才到达的事件。宿主日志可能漏记。日志缺失、摘要失败或中止、回执不符、轮次不完整、收到其他任务的事件，都可能导致证据不完整。这里依赖主 Agent 和摘要模型都完成脚本执行。
- 注入的提醒、持久化时增加了前缀的上传消息、难以区分的重复内容都可能妨碍核对。脱敏若改变日志或摘要内容会破坏校验。
- 保留消息数和变换字段仅由宿主报告。多次压缩或同时存在其他裁剪逻辑时，只能证明消息曾被删除，难以归因到某一次压缩。只有最后一次摘要有第二个来源可核对输出。
- 一部分完整性条件只有 Worker 能观察，Grade 无法全部独立复原。有权限整体重写并重新封存归档的人可以伪造这些条件。原始归档应私下保管。

---

[证据与观察器](evidence.md) · [解读报告](reports.md) · [CI 接入](ci.md)
