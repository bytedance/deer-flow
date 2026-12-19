# 编写任务

[总览与目录](../../README.md) · [English](../en/tasks.md)

任务为两组提出同一个问题。把要评判的行为写进任务，把被测改动留在实验里。先选一个能实际观察的结果，再写一个能让检查失败的反例。

## 运行独立实验

[安装依赖](quick-start.md)后，在 `backend/` 复制执行下面整段命令。五个文件都写在仓库外，结果进入单独的私有归档。实验目录可以随 PR 提交。运行前先审查材料，校验阶段就可能在宿主执行 `probe.py`，试验还可能执行源码补丁、技能代码和指定工具。

```sh
ROOT=$(mktemp -d)
CASE="$ROOT/receipt"
TASK="$CASE/tasks/receipt-demo"
mkdir -p "$TASK/reference/outputs" "$TASK/negative/missing" "$CASE/scripted"
sed 's/deliver-csv-summary/receipt-demo/g' scripts/benchmark/agent_tasks/experiments/smoke.yaml > "$CASE/experiment.yaml"
cat > "$TASK/task.yaml" <<'YAML'
type: artifact_delivery
tier: regression
description: Synthetic test of JSON file delivery.
turns:
  - Write a JSON file at /mnt/user-data/outputs/receipt.json and present the file.
checks:
  - {id: delivered, kind: delivered, path: outputs/receipt.json}
  - {id: parses, kind: json_file, path: outputs/receipt.json}
YAML
printf '%s\n' '{"ok":true}' > "$TASK/reference/outputs/receipt.json"
printf '%s\n' '{"fails":["delivered","parses"],"delivered":[]}' > "$TASK/negative/missing/expect.json"
cat > "$CASE/scripted/receipt-demo.yaml" <<'YAML'
turns:
  - - tool_calls:
        - name: write_file
          args:
            description: Write a synthetic receipt
            path: /mnt/user-data/outputs/receipt.json
            content: '{"ok":true}'
    - tool_calls:
        - name: present_files
          args: {filepaths: [/mnt/user-data/outputs/receipt.json]}
    - text: The receipt is ready.
YAML
export PYTHONPATH=.
uv run --offline python -m scripts.benchmark.agent_tasks validate-tasks --experiment "$CASE"
uv run --offline python -m scripts.benchmark.agent_tasks plan "$CASE"
uv run --offline python -m scripts.benchmark.agent_tasks pipeline "$CASE" --batch smoke --archive "$ROOT/archive"
printf '%s\n' "$ROOT/archive/index.md"
```

应看到 `receipt-demo: ok` 和 **1 对有效结果**。两组都应交付可解析的 JSON。这里没有判断字段值。若想单独测试交付，在任务内的 `negative/unpresented/outputs/receipt.json` 放合法 JSON，在同级案例的 `expect.json` 写入 `{"fails":["delivered"],"delivered":[]}`。

## 输入解析规则

| 参数 | 任务与脚本来源 |
| --- | --- |
| `smoke` 或单独的 YAML 文件 | 内置[任务](../../tasks/)和[脚本](../../scripted/) |
| 目录 `"$CASE"` | `$CASE/experiment.yaml` 选择 `$CASE/tasks/<id>/task.yaml`，脚本模型读取 `$CASE/scripted/<id>.yaml` |

使用本地材料时请传**目录本身**。直接传目录里的 YAML 文件仍会使用内置任务。与内置实验重名时用 `./目录名`。建议显式填写 `name`，省略时默认为 `experiment`。`tasks: ["*"]` 只按 ID 排序选择本地任务。任务为空、选中任务缺失或缺少必要脚本都会阻止计划，系统不会从另一个任务库补齐。使用普通文件和目录，补丁路径相对清单解析。环境配置和观察器授权仍由运行器控制。

普通 `run --out` 和[归档 `run --from-plan`](archive.md) 都传同一个目录。执行冻结计划前会复核定义、输入、判据、脚本与补丁。运行后 Grade 和 Report 使用冻结副本及已有证据。明确需要替换判据时才传 `grade --tasks "$CASE/tasks"`。[Python 接口](python.md) 使用 `spec.load_tasks()`。

## 设计有效的判据

| 想验证什么 | 检查或文件 |
| --- | --- |
| Gateway 记录已交付 | `kind: delivered` 加 `path` |
| 文件存在或 JSON 可解析 | `file_exists` 或 `json_file` 加 `path` |
| 事件次数 | `event` 加 `type` 和可选的 `min_count` |
| 业务规则或请求内容 | `python` 加 `fn: "probe:check_name"`，函数写在本题 `probe.py` |
| 测量成立的场景前提 | 该项设置 `precondition: true`，失败时标记 `scenario_missed` 并排除整对 |
| 报告可见事实 | `report_fields` 从检查结果的 `fields` 中选取审查过的数值或布尔路径 |

对照阅读 [CSV 任务](../../tasks/deliver-csv-summary/task.yaml)和[判据实现](../../tasks/deliver-csv-summary/probe.py)。标准答案放在 `hidden/`。判据接收 `ProbeContext`，可以返回含 `passed`、`fields` 和 `detail` 的映射。遇到格式错误的产物应正常判失败。抛出异常可能把试验变成评测错误，导致真实失败退出比较。输入数值精确时按十进制精确比较。题目明确排除的重复键、非有限数、错误列、填充空白的 ID 和额外字段都要有对应检查。

- `reference/` 和每个 `positive/<case>/` 中所有检查都要通过。覆盖不同的合法写法。每个 `negative/<case>/` 实际失败集合须恰好等于 `expect.json` 中非空的 `fails`。每个检查至少有一个反例。将此教学样例用作正式任务前，还要覆盖文件缺失、格式损坏和数值错误。
- 任务级 `requires` 描述[环境能力](environments.md)，检查级 `requires` 声明[证据](evidence.md)。观测样例可使用完整的 `evidence.json` 或[相对参考样本的补丁](evidence.md)。
- ID 由小写字母、数字和连字符组成，以字母或数字开头。实验中填写任务 ID。变更后重新自检。

## 分轮提供材料

首轮之前上传的文件直接放在 `seed/uploads/`，使用非隐藏的普通文件。后续轮次的文件直接放在 `materials/`。所有上传文件名都要唯一。`turns` 可以混合使用两种形式。

```yaml
turns:
  - text: Draft a note from the first source.
    uploads: [first.txt]
    snapshots: [uploads/first.txt, outputs/note.txt]
  - Review the draft.
  - text: Integrate the update and present the note.
    uploads: [update.txt]
    snapshots: [outputs/note.txt]
```

Worker 每轮开始前核对实际上传的字节，等到上一轮终态事件后才继续。异常结束会终止后续轮次。快照必须在 `uploads/`、`workspace/` 或 `outputs/` 下，校验拒绝绝对路径、链接、隐藏组件和向上跳转。

`turns.json` 列出每轮 Run ID、可见文件、快照摘要和 `missing`。实际内容在从 1 开始的 `snapshots/<turn>/`。抓取时没有草稿是可观察的事实。已经抓到的文件事后丢失会破坏校验。最终交付仍检查最终用户数据和交付事件。

```sh
uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k 'turn_materials or turn_schedule'
```

两轮和六轮测试会在测试临时目录写入 `editing-diagnostics.json`。分别查看盲写拦截、实际回读、重试参数和终稿重复行。脚本规定了如何恢复，无法据此估计真实模型的恢复频率。

---

[脚本模型](scripts.md) · [证据与观察器](evidence.md) · [判分规则](grading.md)
