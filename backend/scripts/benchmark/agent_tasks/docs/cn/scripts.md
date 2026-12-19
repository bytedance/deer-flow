# 脚本模型

[总览与目录](../../README.md) · [English](../en/scripts.md)

如果问题涉及 Gateway 发给模型的请求、工具如何处理调用，或者重试如何影响持久化状态，就可以固定模型响应。脚本提供响应，Gateway、中间件、工具、流式处理和持久化仍按真实路径执行。

## 为任务绑定脚本

在[独立目录](tasks.md)中，`scripted/` 与 `tasks/` 同级。每个脚本任务使用一份 `scripted/<任务 ID>.yaml`，两组共用。传入单个 YAML 文件时使用内置[脚本目录](../../scripted/)。可以对照阅读[交付脚本](../../scripted/deliver-csv-summary.yaml)与 [CSV 任务](../../tasks/deliver-csv-summary/task.yaml)。在实验中使用以下模型配置。

```yaml
model:
  name: scripted
  display_name: Scripted
  use: scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel
  model: scripted
```

`turns` 每个元素对应一轮用户消息，内部是非空的模型响应步骤列表。一步可以返回文字、带名称和参数映射的工具调用，或两者同时返回。工具返回后要安排下一步响应，最后用一条回答结束本轮。轮次数要与任务一致。Plan 会提前读取脚本。调用步数超出脚本、脚本不可读或调用者不受支持时，要先排查测试脚本本身。

## 验证重试

[工具结果场景](../../scripted/system-stable-tool-result.yaml)预先提供 `seed/uploads/note.txt`。模型先读文件，回答时第一次返回 HTTP 429。宿主重试相同请求后能拿到 `lantern`。

```yaml
position: ledger
turns:
  - - tool_calls: [{name: read_file, args: {description: Read the note, path: /mnt/user-data/uploads/note.txt}}]
    - {raise: {status: 429, times: 1}, text: lantern}
```

| 步骤 | 效果 |
| --- | --- |
| `raise: {status: 503}` | 每次都返回供应商状态错误，可加 `code` 和 `message` 模拟 SDK 元数据 |
| `raise: {error: timeout}` 或 `{error: connection}` | 模拟传输错误 |
| `raise: {status: 429, times: 1}` 并给出响应 | 第一次失败，下一次应答。正整数 `times` 写在 **raise 映射内部** |
| `raise: synthetic fault` | 抛出未识别错误，用来测试未知错误的处理路径，与已知供应商错误区分 |
| `block: true` | 持续等待取消，为这类测试设置较短的总时限 |

重试恢复和最终供应商失败适用不同的[判分规则](grading.md)。需要核对每次尝试和最终状态。脚本能制造失败，是否重试由宿主决定。

## 历史变化后如何定位步骤

- `position: history` 根据会话中最后一个 `scripted:<turn>:<step>` 响应 ID 定位。两个序号都从零开始。系统提示和工具列表不决定回答内容。
- `position: ledger` 可以在历史被裁剪或压缩后继续。以上一次成功响应的输入为准，相同输入会重放该步骤，输入变化才前进。抛异常不会前进。输入包括角色、内容、工具调用和结果关联，忽略消息 ID。连续两个输入完全相同的独立请求也会被当成重试。
- 在试验目录查看 `script-progress.jsonl`，对照输入、重试次序和工具事件，解释重复或跳步。测试[上下文预算边界](middleware.md)或压缩时使用 ledger。

## 单独回答摘要请求

测试摘要中间件时，在 `turns` 旁加入以下顶层字段。

```yaml
summary:
  text: A synthetic summary of the prior turns.
  markers: {heading: "## ACTIVE USER REQUIREMENTS"}
```

摘要调用返回固定文本，不消耗主 Agent 步骤。响应元数据记录指令前缀中标记的出现次数。找不到前缀边界时计数未知。实测为零说明找到了边界，且指令中没有该标记。更换前缀的完整例子见[上下文压缩](compaction.md)。

[脚本模型](../../runtime/scripted_model.py)基于输入、绑定的工具定义和输出，按每四个字符一个 token 估算用量。可用来排查输入规模变化。真实账单、模型自主选工具的能力、摘要质量和子 Agent 表现都需要另行验证。

在 `backend/` 下运行以下测试，核对故障模拟和步骤定位。

```sh
uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'scripted_model or scripted_ledger'
```

---

[编写任务](tasks.md) · [中间件源码](middleware.md) · [上下文压缩](compaction.md) · [判分规则](grading.md)
