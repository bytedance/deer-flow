# 编写任务

[总览与目录](../../README.md) · [English](../en/tasks.md)

任务为两组提出同一个问题。把要评判的行为写进任务，把被测改动留在实验里。先选一个能实际观察的结果，再写一个能让检查失败的反例。

## 用四个文件创建任务

在[已安装依赖](quick-start.md)的临时检出里练习。以下文件路径相对 `backend/scripts/benchmark/agent_tasks/`，缺少的父目录请一并创建。CLI 在这套库里按 ID 找任务，实验 YAML 可以放在仓库外。

**1. `tasks/receipt-demo/task.yaml`**。目录名提供任务 ID。给 Agent 的是绝对路径，检查使用相对用户数据目录的路径。

```yaml
type: artifact_delivery
tier: regression
description: Synthetic test of JSON file delivery.
turns:
  - Write a JSON file at /mnt/user-data/outputs/receipt.json and present the file.
checks:
  - {id: delivered, kind: delivered, path: outputs/receipt.json}
  - {id: parses, kind: json_file, path: outputs/receipt.json}
```

**2. `tasks/receipt-demo/reference/outputs/receipt.json`**。用 UTF-8 保存 `{"ok":true}`。参考目录代表正确的最终状态。

**3. `tasks/receipt-demo/negative/missing/expect.json`**。这个反例不放输出文件，并明确记录交付列表为空。

```json
{"fails": ["delivered", "parses"], "delivered": []}
```

**4. `scripted/receipt-demo.yaml`**。脚本驱动测试 Gateway 中真实的文件工具，判据独立保存在任务内。

```yaml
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
```

回到 `backend/` 运行以下命令。先创建私有目录，再复用 [smoke 配置](../../experiments/smoke.yaml)，换成刚创建的任务。

```sh
CASE=$(mktemp -d)
sed 's/deliver-csv-summary/receipt-demo/g' scripts/benchmark/agent_tasks/experiments/smoke.yaml > "$CASE/receipt.yaml"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks validate-tasks receipt-demo
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline "$CASE/receipt.yaml" --batch smoke --archive "$CASE/archive"
```

应得到一个有效配对，两组各两项检查全部通过。这个例子验证了交付和 JSON 语法。字段值错误的合法 JSON 仍可能通过。要单独验证交付失败，可在 `negative/unpresented/outputs/receipt.json` 放入合法 JSON，并在该反例的 `expect.json` 写入 `{"fails":["delivered"],"delivered":[]}`。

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
- 任务级 `requires` 描述[环境能力](environments.md)，检查级 `requires` 声明[证据](evidence.md)。依赖观测的场景需要在示例目录中提供对应的 `evidence.json`。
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
