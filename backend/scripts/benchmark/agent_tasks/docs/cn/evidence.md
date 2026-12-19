# 证据与观察器

[总览与目录](../../README.md) · [English](../en/evidence.md)

按判据需要的事实声明证据。证据 ID 指定含义和主版本，提供方负责产出该事实。执行器在装配前选择可信提供方，两组冻结同一个选择。

## 选择来源

| 证据 | 来源和范围 | 能证明什么 |
| --- | --- | --- |
| `artifacts.v1` | 原生 `user-data/` 与 `user-data.manifest.json`，主 Agent 或子 Agent | 最终文件。是否交付要核对交付回执 |
| `run_events.v1` | 原生 `events.jsonl`、`runs.json`，主 Agent | 已记录的日志、终态、交付和 Run 用量 |
| `conversation_state.v1` | 采集到的原生 `state.json`，主 Agent | 持久化会话状态。有的试验可能缺少可用状态 |
| `model_requests.v1` | 已批准的[请求观察器](../../../../../tests/support/agent_tasks_observer.py) | 经过变换、到达物理模型调用边界的请求事实 |
| `context_compaction.v1` | 已批准的[事件观察器](../../../../../tests/support/agent_tasks_compaction.py) | 由宿主报告，并与日志和状态核对过的压缩事件 |

[契约](../../core/evidence/contract.py)还定义了 `context_budget.v1`、`tool_raw_results.v1` 和 `tool_visible_results.v1`。现有测试入口不提供这些观察器。工具场景按调用 ID 和回执关联会话状态。

## 声明需求

[重试检查](../../tasks/system-stable-tool-result/task.yaml)同时声明模型请求与会话状态。任务顶层的 `requires` 用于声明环境能力。

```yaml
checks:
  - id: retry-observed
    kind: python
    fn: "probe:retry_observed"
    requires: [model_requests.v1, conversation_state.v1]
```

实验中可以另外指定必需或探索性的证据。

```yaml
evidence:
  required: [run_events.v1]
  optional: [model_requests.v1]
```

[解析逻辑](../../core/evidence/resolve.py)按 ID 合并并排序。必需优先于可选，调用范围取并集。原生提供方能满足时优先使用。一个实现提供多项选中能力时只加载一次。必需证据有缺口会阻止计划，可选证据的缺口会保留原因。查找 `no_provider`、`ambiguous_provider`、`version_incompatible`、`scope_not_covered`、`not_approved` 或请求与提供方冲突等原因。

## 使用获准的测试观察器

[准备环境](quick-start.md)后在 `backend/` 使用[测试入口](../../../../../tests/support/agent_tasks_offline.py)执行离线 Plan 和 Run。预览和执行的 ID 相互独立。普通 Grade 和 Report 无需安装观察器。

```sh
EXPERIMENT=compaction-observation
NEW_DIR=$(mktemp -d)
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline plan "$EXPERIMENT" --out "$NEW_DIR/preview"
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline run "$EXPERIMENT" --out "$NEW_DIR/run"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$NEW_DIR/run"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$NEW_DIR/run"
```

普通入口的批准列表为空。测试入口只对当前调用批准测试实现，为两组固定协议标记，并拒绝真实模型。测试观察器走真实宿主生命周期。生产观察器应作为独立扩展包审查和发布。

## 核对挂载位置和身份

- `MODEL_LOGICAL` 包围一次逻辑决策。`MODEL_PHYSICAL` 看到请求变换后的各次尝试。重试可能再次经过物理边界。两者都看不到最终序列化的 HTTP 正文、SDK 内部重试、供应商接受情况或中间件内部的临时变量。
- [采集器](../../runtime/collector.py)记录 Run、轮次、调用方、逻辑调用、尝试序号和挂载位置。请求观察器记录按顺序排列的角色、内容与工具摘要、长度以及获准的标记次数，省略消息正文。系统提示摘要保留内容和块顺序，排除动态生成的消息 ID。
- 默认范围为主 Agent。标为 `subagent:<name>` 的调用方必须在计划范围内。采集和离线读取都会拒绝错误的调用方或挂载位置。宿主事件通过 `event` 身份和观察器 `registration` 关联，模型调用使用 `call` 和挂载位置。
- 试验内包含 `observations/manifest.json` 和选中的 `<证据 ID>.jsonl` 文件。[清单校验](../../core/evidence/manifest.py)核对成员、提供方、摘要、序列和试验身份。删除、增加、改写、链接文件，或观察器集合与计划不符，都会使该次试验失效。未受影响的配对仍可评分。

## 读取已验证的视图

Python 判据通过 `ctx.state` 读取原生状态，通过声明过的证据读取器访问观测记录。以下辅助函数返回完整的主 Agent 尝试记录，供后续检查使用。

```python
def lead_attempts(ctx):
    view = ctx.evidence.get("model_requests.v1")
    records = view.require()
    if not view.complete:
        raise ValueError("incomplete model request evidence")
    return [row for row in records if row.call and row.call.caller == "lead"]
```

[读取器](../../core/evidence/reader.py)拒绝访问检查未声明的证据。`require()` 检查可用性。计数前还要独立检查完整性。只有覆盖足够时，存在但为空的序列才有意义。

| 视图 | 含义 |
| --- | --- |
| `not_requested` 或 `state == "not_selected"` | 计划未请求或未选用，查看选择原因 |
| 已选用提供方但显示 `unobserved` | 证据缺失，不能用空列表表示 |
| `available` 且 `complete == False` | 覆盖不完整。可能读到部分记录，依赖该证据的必需检查仍无法评分 |
| `available` 且完整 | 可以使用记录。对宿主事件要看 `expected` 和 `basis` 如何确认零事件 |
| 校验失败 | 不返回视图。Grade 将该试验归为评测错误 |

缺失和不完整分别显示为 `unobserved` 和 `partial_evidence`。有原因时报告会一并展示。如何独立确认事件为零见[上下文压缩](compaction.md)。

## 不启动 Worker 测试判据

先写完整的 [reference/evidence.json](../../tasks/compaction-single/reference/evidence.json)。`conversation_state.v1` 映射为对象，需要日志时将 `run_events.v1` 映射到示例事件，每个观测 ID 映射到按序排列的观测记录数组，从 1 开始。`execution_id` 使用 32 个零，任务 ID 与实际任务一致，组别为 `fixture`，重复序号为 1。未显式提供示例日志时，自检按正常交付处理。

`positive/` 和 `negative/` 下的每个案例可以提供完整的 `evidence.json`，也可以只写非空的 JSON Patch 文件 `evidence.patch.json`，二选一。每个补丁都从该任务的原始参考样本开始。下面的[实际反例](../../tasks/compaction-single/negative/other-kept-count/evidence.patch.json)只改变记录中保留的消息数。

```json
[
  {"op": "replace", "path": "/context_compaction.v1/0/facts/kept_message_count", "value": 1}
]
```

同目录的 [expect.json](../../tasks/compaction-single/negative/other-kept-count/expect.json) 指定只有 `sources` 应失败。自检在内存中应用补丁，从展开结果读取日志和观测，核对实际失败集合。缺少参考样本、补丁无效或失败项改变都会导致校验失败。差异太多时直接写完整样例。两种形式都只用于校验，均不进入试验快照，也不会修改实际采集的证据。

观察器保持只读。优先复用已有[扩展挂载位置](../../../../../packages/extension-api/deerflow_extension_api/placement.py)和[契约](../../../../../packages/extension-api/deerflow_extension_api/contracts.py)。采集可由其他读取者复查的事实，判分交给离线判据。提供方由执行器控制，预览不产生试验记录或额外模型调用。

---

[上下文压缩](compaction.md) · [判分规则](grading.md) · [回归矩阵](regression.md)
