# 中间件源码

[总览与目录](../../README.md) · [English](../en/middleware.md)

改动 Harness 里的 Python 行为时使用 `source_patch`。依次回答三个问题。Worker 加载的是预期代码吗？本轮触发了目标分支吗？得到的请求满足约束吗？

## 试跑已审查的补丁

[准备环境](quick-start.md)后在 `backend/` 运行。这个例子让 A 组恢复旧行为，B 组运行当前代码。先阅读[反向补丁](../../experiments/patches/9171-revert.patch)。Worker 会用本机权限执行受信任的 Python 代码。

```sh
CASE=$(mktemp -d)
mkdir "$CASE/patches"
cp scripts/benchmark/agent_tasks/experiments/patches/9171-revert.patch "$CASE/patches/reviewed.patch"
cat > "$CASE/prompt.yaml" <<'YAML'
name: prompt-replay
model:
  name: scripted
  display_name: Scripted
  model: scripted
  use: scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel
tasks: [system-stable-tool-result]
trials: 1
subject:
  harness: {revision: HEAD}
intervention:
  type: source_patch
  control: {patch: patches/reviewed.patch}
  treatment: {patch: null}
YAML
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline plan "$CASE/prompt.yaml"
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline "$CASE/prompt.yaml" --batch pilot --archive "$CASE/archive"
```

打开 `$CASE/archive/index.md`。应有一个有效配对，只有 A 组的 `system-stable` 失败。这道题要求的模型请求证据由测试入口提供。

### 换成自己的改动

1. 选择一个基线，保持 Harness 干净。加载实验时 `HEAD` 会解析为完整的本地提交 ID，也可以直接写完整提交 ID。即使是浅克隆，检出的 Harness 也必须与指定 Git 树一致。
2. 从基线生成相对仓库根目录的标准 Git diff。例如，将 `CANDIDATE` 设为本地候选提交，在 `backend/` 运行 `git -C .. diff HEAD "$CANDIDATE" -- backend/packages/harness/deerflow/`，逐段审查后把结果保存在 `$CASE/patches/`。只支持修改该子树已有的 Python 模块。排除新增、删除、移动、权限变化、二进制和链接。
3. 测试正向改动时设置 `control: {patch: null}`，让 `treatment.patch` 指向 YAML 所在目录下的新补丁相对路径。两组可以都带有相同的辅助调整，最终代码必须不同。保持 Gateway、扩展 API、依赖、评测器、设置和任务材料一致。选择真正触发目标分支的[任务](tasks.md)。
4. 重新预览并查看模块差异。修改后用新计划执行。要证明确实触发了目标行为，还需要检查运行结果。

[源码准备逻辑](../../core/materials/harness.py)在两份独立目录中应用补丁。Plan 冻结源码树、补丁和宿主代码的摘要以及预览导入信息。源码实验允许两组装配描述相同。每次试验都必须匹配本组预览。`settings_sha256` 覆盖密钥展开前写出的配置和 Run 上下文，仅对已固定的 SQLite 和技能目录路径做归一化。两组预览的设置摘要必须一致。

在已封存的 `subject.json` 中核查模块来源、已加载文件的摘要和未加载的目标模块。父进程和离线评分分别按计划核验回执。摘要用于发现可信执行中的漂移，无法隔离恶意代码。

## 验证工具调用前后的系统提示

运行 [system-prompt-stability](../../experiments/system-prompt-stability.yaml) 中针对 [#9171](https://github.com/bytedance/deer-flow/pull/9171) 的两个场景。反向补丁撤销了 `71d6e30ca` 的相关修改。

```sh
PROMPT=$(mktemp -d)
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline system-prompt-stability --batch smoke --archive "$PROMPT"
```

- `system-stable-tool-result` 读取便笺，工具成功后，后续模型调用发生重试。`system-stable-first-durable` 首次在会话中创建持久字段。
- 在状态中按工具名和调用 ID 匹配成功结果，再核对后续请求中依次出现的调用和回执。其他工具的成功结果无法代替目标回执。先确认系统提示摘要非空、规定的协议标记各出现一次，再比较摘要。
- 预期有 **2 对有效结果**，A 组通过 0/2，B 组通过 2/2。A 组应只失败 `system-stable`。这里覆盖绑定工具的请求，无工具请求由组件测试覆盖。供应商如何处理思考签名仍需另行验证。

## 测量恰好装下当前消息的预算边界

针对 [#9191](https://github.com/bytedance/deer-flow/pull/9191)，A 组恢复旧的 `>=` 拒绝条件，B 组保留 `>` 判断。两份补丁都把提示中的日期固定为 2026-12-19。先跑[校准实验](../../experiments/context-budget-calibration.yaml)。

```sh
BUDGET=$(mktemp -d)
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline context-budget-calibration --batch smoke --archive "$BUDGET"
```

查看 `grades/<grade-id>/grades.jsonl` 两行中校准检查的 `fields`。第二轮主 Agent 首次请求应包含两轮内容。两组数据必须彼此一致，并与[已有校准](../../tasks/budget-exact/hidden/calibration.json)一致。有差异时暂缓判断边界结果。

模型窗口扣除输出预留 1,024、系统提示 2,247 和工具定义 5,289，得到可用消息预算。受保护消息需要 27 个 token，历史占用 760。恰好剩下 27 时，修正后的策略可以只保留当前消息。在同一个 Shell 运行[三个档位](../../experiments/context-budget-boundary.yaml)。

```sh
PYTHONPATH=.:tests uv run --offline python -m support.agent_tasks_offline pipeline context-budget-boundary --batch smoke --archive "$BUDGET"
```

| 窗口 | 可用预算 | A 组历史 token | B 组历史 token |
| ---: | ---: | ---: | ---: |
| 8,586 | 26 | 760 | 760 |
| 8,587 | 27 | 760 | 0 |
| 8,588 | 28 | 0 | 0 |

查看 `scenario`、`current-kept`、`history` 和 `state-intact`。核对系统提示和当前消息摘要、所保留历史与校准消息的对应关系，以及持久状态中的两轮记录。预期有 **3 对有效结果**，只有 A 组 `budget-exact` 的 `history` 失败。前提未命中会得到带 `scenario_missed` 的 `eval_error`，整对排除。命中边界后的真实失败计入成绩。

### 有意改变输入后重新校准

保留旧归档。审查输入变化，重跑校准，将两组一致的字段以及 A 组执行 ID、封存摘要和评分器摘要写入各自的 `budget-{below,exact,above}/hidden/calibration.json`。将 `window` 和对应任务的 `context_window` 设为预留、系统、工具和受保护消息用量之和，分别偏移 −1、0、+1。更新样例请求，执行 `validate-tasks`，重跑三个档位。这些数字只描述脚本请求，不能据此推断供应商账单。

---

[证据与观察器](evidence.md) · [解读报告](reports.md) · [排错与隐私](operations.md)
